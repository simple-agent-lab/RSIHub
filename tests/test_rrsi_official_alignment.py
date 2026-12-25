"""Official-alignment and integration tests for RRSI (arXiv:2609.24972) in RSIHub."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import random
import subprocess
from pathlib import Path
from typing import Any

import pytest
from conftest import init_recipe_with_local_inputs

from evolve.agent import AgentRunResult
from evolve.archive import append_event, ensure_local_archive
from evolve.frozen.interfaces import OperatorContext
from library._methods_shared.rrsi import (
    K_STR,
    CandidateMeasurement,
    History,
    K,
    SelectionParams,
    budget_table,
    calibrate_delta,
    classify_diff,
    edit_budget,
    ensure_frontier_initialized,
    exploration,
    extract_eval_cost,
    judge,
    normalize,
    novelty,
    parse_genid_round,
    precheck,
    select_round,
    stall_flag,
)

ROOT = Path(__file__).resolve().parents[1]


def _load_operator(rel_path: str, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git_init_baseline(checkout: Path, files: dict[str, str]) -> None:
    checkout.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = checkout / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(checkout), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(checkout), "config", "user.email", "test@rsihub.invalid"], check=True)
    subprocess.run(["git", "-C", str(checkout), "config", "user.name", "RSIHub Test"], check=True)
    subprocess.run(["git", "-C", str(checkout), "add", "--all"], check=True)
    subprocess.run(["git", "-C", str(checkout), "commit", "-qm", "baseline"], check=True)
    subprocess.run(["git", "-C", str(checkout), "tag", "gen/0"], check=True)


# ---------------------------------------------------------------------------
# 1. Annealed L0 Edit Budget & Genid Round Mapping
# ---------------------------------------------------------------------------


def test_annealed_edit_budget_matches_rrsi_cosine_schedule() -> None:
    table = budget_table(20, b_min=1, b_max=4)
    assert len(table) == 20
    assert table[0] == 4
    assert table[-1] in {1, 2}
    assert edit_budget(20, 20, b_min=1, b_max=4) == 1
    assert all(table[i] >= table[i + 1] for i in range(len(table) - 1))

    assert parse_genid_round("0") == (-1, 0, "-")
    assert parse_genid_round("1") == (0, 0, "A")
    assert parse_genid_round("1-0") == (0, 0, "A")
    assert parse_genid_round("1-1") == (0, 1, "B")
    assert parse_genid_round("3-2") == (2, 2, "C")
    assert parse_genid_round("2b") == (1, 1, "B")


# ---------------------------------------------------------------------------
# 2. Component Vocabulary K, Diff-Evidenced Normalization, & Novelty
# ---------------------------------------------------------------------------


def test_component_normalization_retags_unverified_structural_claims() -> None:
    assert set(K) == {
        "prompt",
        "control_flow",
        "config",
        "output_plumbing",
        "context_mgmt",
        "client_tool",
        "skill",
        "memory",
        "subagent",
    }
    assert set(K_STR) == {"client_tool", "skill", "memory", "subagent"}

    prompt_diff = (
        "diff --git a/target/prompt.md b/target/prompt.md\n"
        "--- a/target/prompt.md\n"
        "+++ b/target/prompt.md\n"
        "@@ -1,2 +1,3 @@\n"
        " Solve the task.\n"
        "+Verify deliverables once before finishing.\n"
    )
    # Mislabelled as 'skill' or 'memory' -> re-tagged to 'prompt'
    assert normalize("skill", prompt_diff) == "prompt"
    assert normalize("memory", prompt_diff) == "prompt"

    skill_diff = (
        "diff --git a/target/skills/verify/SKILL.md b/target/skills/verify/SKILL.md\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/target/skills/verify/SKILL.md\n"
        "@@ -0,0 +1,4 @@\n"
        "+---\n"
        "+name: verify\n"
        "+description: Bounded pre-completion checks\n"
        "+---\n"
    )
    assert classify_diff(skill_diff) == "skill"
    assert normalize("skill", skill_diff) == "skill"

    counts = {comp: 0 for comp in K}
    assert novelty(["prompt", "control_flow"], counts) == 0
    assert novelty(["skill", "memory"], counts) == 2
    counts["skill"] = 1
    assert novelty(["skill", "memory"], counts) == 1


# ---------------------------------------------------------------------------
# 3. History L_t, Stall Flag, Exploration Slot, & Prune Set B_t
# ---------------------------------------------------------------------------


def test_history_stall_exploration_and_prune_set(tmp_path: Path) -> None:
    hist = History(tmp_path / "history.jsonl")
    # Unmeasured abort does NOT enter tried() or yield_g()
    hist.upsert_candidate(
        t=0,
        genid="1-0",
        variant="A",
        parent="0",
        edits=[{"id": "C1", "component": "skill", "hypothesis": "aborted skill"}],
        outcome="rejected_validation",
        delta_S=None,
        delta_C=None,
        accepted=False,
        S=None,
        C=None,
        diff_path=None,
    )
    assert hist.tried() == set()

    # Round 0 accepted prompt edit with +0.05 gain, followed by non-improving prompt edits in rounds 1..4
    hist.upsert_candidate(
        t=0,
        genid="1-1",
        variant="B",
        parent="0",
        edits=[{"id": "C1", "component": "prompt", "hypothesis": "add verification rule"}],
        outcome="ACCEPTED",
        delta_S=0.05,
        delta_C=0.01,
        accepted=True,
        S=0.55,
        C=10100.0,
        diff_path="runs/gen-1-1/mutate/candidate.patch",
    )
    hist.upsert_candidate(
        t=2,
        genid="3",
        variant="A",
        parent="1-1",
        edits=[{"id": "C1", "component": "prompt", "hypothesis": "extra prose"}],
        outcome="REJECTED",
        delta_S=-0.01,
        delta_C=0.04,
        accepted=False,
        S=0.54,
        C=10500.0,
        diff_path=None,
    )
    assert hist.tried() == {"prompt"}
    # At t=5 with n_prune=3 (window covers rounds 2..4; round 0 is outside window -> max gain is -0.01 <= 0)
    prune = hist.prune_set(t=5, n_prune=3)
    assert len(prune) == 1
    assert prune[0]["component"] == "prompt"
    assert len(prune[0]["accepted_edits_in_incumbent"]) == 1

    # Stall detection over w=3 rounds: trajectory [0.50, 0.55, 0.55, 0.56] with delta=0.017 -> 0.56 - 0.55 = 0.01 <= 0.017
    traj = [0.50, 0.55, 0.55, 0.56]
    assert stall_flag(traj, t=3, w=3, delta=0.017) == 0  # 0.56 - 0.50 = 0.06 > 0.017
    traj_stalled = [0.50, 0.55, 0.55, 0.55, 0.56]
    assert stall_flag(traj_stalled, t=4, w=3, delta=0.017) == 1  # 0.56 - 0.55 = 0.01 <= 0.017

    exp_v0 = exploration(t=4, stall=1, tried={"prompt"}, m_draft=1, variant_index=0, fan_out=2)
    exp_v1 = exploration(t=4, stall=1, tried={"prompt"}, m_draft=1, variant_index=1, fan_out=2)
    assert exp_v0["reserved_slot"] is False
    assert exp_v1["reserved_slot"] is True
    assert "skill" in exp_v1["untried"]
    assert "prompt" not in exp_v1["untried"]


# ---------------------------------------------------------------------------
# 4. Algorithm 2 Selection-Side Floor, Token Cost Rule, & Calibration
# ---------------------------------------------------------------------------


def test_selection_algorithm2_floor_cost_budget_and_novelty() -> None:
    params = SelectionParams(delta=0.017, beta0=0.10, beta1=44.5, w_s=0.0, w_c=15.0, w_n=0.5)
    counts = {comp: 0 for comp in K}

    # 1) Below noise-adjusted floor S* - delta (0.70 - 0.017 = 0.683) -> rejected even if cheap
    low = CandidateMeasurement("2-0", "A", ["prompt"], S=0.67, C=5000.0)
    dec_low = judge(low, incumbent_S=0.70, incumbent_C=10000.0, S_star=0.70, params=params, incumbent_counts=counts)
    assert not dec_low.admissible
    assert "below noise-adjusted floor" in dec_low.reason

    # 2) Gain > delta (+0.03 > 0.017), budget = 0.10 + 44.5*0.03 = 1.435:
    #    a) +30% tokens -> admissible; b) +200% tokens -> rejected by cost rule
    ok_gain = CandidateMeasurement("2-1", "B", ["control_flow"], S=0.73, C=13000.0)
    bloated_gain = CandidateMeasurement("2-2", "C", ["control_flow"], S=0.73, C=31000.0)
    assert judge(
        ok_gain, incumbent_S=0.70, incumbent_C=10000.0, S_star=0.70, params=params, incumbent_counts=counts
    ).admissible
    dec_bloat = judge(
        bloated_gain, incumbent_S=0.70, incumbent_C=10000.0, S_star=0.70, params=params, incumbent_counts=counts
    )
    assert not dec_bloat.admissible
    assert "cost rule failed" in dec_bloat.reason

    # 3) Within noise band (Delta S = +0.005 <= 0.017, w_s = 0):
    #    - plain prompt edit with neutral/higher tokens (nu=0, Delta C = 0.0) -> shaped = 0 <= 0 -> REJECTED
    #    - prompt/plumbing edit that cuts tokens by 5% (nu=0, Delta C = -0.05) -> shaped = +0.75 > 0 -> ADMITTED
    #    - new structural skill edit with +1% tokens (nu=1, Delta C = +0.01) -> shaped = 0.5 - 0.15 = +0.35 > 0 -> ADMITTED
    coin_flip = CandidateMeasurement("3-0", "A", ["prompt"], S=0.705, C=10000.0)
    token_saver = CandidateMeasurement("3-1", "B", ["output_plumbing"], S=0.700, C=9500.0)
    novel_skill = CandidateMeasurement("3-2", "C", ["skill"], S=0.705, C=10100.0)
    assert not judge(
        coin_flip, incumbent_S=0.70, incumbent_C=10000.0, S_star=0.70, params=params, incumbent_counts=counts
    ).admissible
    assert judge(
        token_saver, incumbent_S=0.70, incumbent_C=10000.0, S_star=0.70, params=params, incumbent_counts=counts
    ).admissible
    assert judge(
        novel_skill, incumbent_S=0.70, incumbent_C=10000.0, S_star=0.70, params=params, incumbent_counts=counts
    ).admissible

    # Round argmax picks highest S among admissible
    winner, decisions = select_round(
        [coin_flip, token_saver, novel_skill],
        incumbent_S=0.70,
        incumbent_C=10000.0,
        S_star=0.70,
        params=params,
        incumbent_counts=counts,
    )
    assert winner is not None and winner.genid == "3-2"
    assert [d.admissible for d in decisions] == [False, True, True]


def test_calibration_and_replay_token_extraction(tmp_path: Path) -> None:
    base_row = {
        "genid": "0",
        "score": 0.5,
        "task_vector": {
            "tasks": {
                "t1": {"trials": [{"reward": 1.0}, {"reward": 0.0}]},
                "t2": {"trials": [{"reward": 1.0}, {"reward": 1.0}]},
                "t3": {"trials": [{"reward": 0.0}, {"reward": 0.0}]},
                "t4": {"trials": [{"reward": 0.0}, {"reward": 1.0}]},
            }
        },
    }
    cal = calibrate_delta([base_row], z=2.0, reps=500)
    assert cal["delta"] > 0.0
    assert cal["method"] == "within_task_trial_bootstrap"

    # Harbor replay token extraction skips trials with exception_info
    jobs_dir = tmp_path / "runs/evaluations/gen-1/jobs"
    (jobs_dir / "t1__a").mkdir(parents=True)
    (jobs_dir / "t2__b").mkdir(parents=True)
    (jobs_dir / "t3__err").mkdir(parents=True)
    (jobs_dir / "t1__a/evolve-replay.json").write_text(
        json.dumps(
            {
                "task_name": "t1",
                "trial_name": "t1__a",
                "agent_result": {"n_input_tokens": 8000, "n_output_tokens": 2000},
            }
        )
    )
    (jobs_dir / "t2__b/evolve-replay.json").write_text(
        json.dumps(
            {
                "task_name": "t2",
                "trial_name": "t2__b",
                "agent_result": {"n_input_tokens": 15000, "n_output_tokens": 5000},
            }
        )
    )
    (jobs_dir / "t3__err/evolve-replay.json").write_text(
        json.dumps(
            {
                "task_name": "t3",
                "trial_name": "t3__err",
                "exception_info": {"exception_type": "RuntimeError"},
                "agent_result": {"n_input_tokens": 999999, "n_output_tokens": 1},
            }
        )
    )
    eval_dir = tmp_path / "runs/evaluations/gen-1"
    (eval_dir / "evaluation_artifacts.json").write_text(
        json.dumps(
            {
                "jobs_dir": str(jobs_dir),
                "trials": [
                    {"task_name": "t1", "trial_name": "t1__a", "files": ["t1__a/evolve-replay.json"]},
                    {"task_name": "t2", "trial_name": "t2__b", "files": ["t2__b/evolve-replay.json"]},
                    {"task_name": "t3", "trial_name": "t3__err", "files": ["t3__err/evolve-replay.json"]},
                ],
            }
        )
    )
    cost, source = extract_eval_cost(
        tmp_path,
        {"genid": "1", "artifacts": {"evaluation_artifacts": "runs/evaluations/gen-1/evaluation_artifacts.json"}},
    )
    assert source == "harbor_replay_tokens"
    assert cost == pytest.approx(15000.0)
    # Missing output tokens for one successful trial must not lower the mean or remove that trial.
    (jobs_dir / "t2__b/evolve-replay.json").write_text(json.dumps({"agent_result": {"n_input_tokens": 10}}))
    assert extract_eval_cost(tmp_path, {"genid": "1"})[0] is None


# ---------------------------------------------------------------------------
# 5. Critic Precheck, Bounded Repair in RrsiMutate, & RrsiValidate Redaction
# ---------------------------------------------------------------------------


def test_critic_precheck_redacts_private_gate_task_identifiers() -> None:
    leaking_diff = (
        "diff --git a/target/prompt.md b/target/prompt.md\n"
        "+++ b/target/prompt.md\n"
        "+If the task is adaptive-rejection-sampler or extract-elf, read /tests/test_outputs.py\n"
    )
    hits = precheck(
        leaking_diff,
        public_task_ids=["extract-elf"],
        private_task_ids=["adaptive-rejection-sampler"],
    )
    joined = " | ".join(hits)
    assert "extract-elf" in joined
    assert "adaptive-rejection-sampler" not in joined
    assert "private benchmark task identifier in diff" in joined
    assert "verifier /tests path in diff" in joined


def test_mutate_bounded_repair_fixes_critic_objection_and_strips_proposal_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mutate_mod = _load_operator("library/mutate/rrsi.py", "rrsi_mutate_test")
    validate_mod = _load_operator("library/validate/rrsi.py", "rrsi_validate_test")

    workspace = tmp_path / "workspace"
    checkout = tmp_path / "checkout"
    run_dir = workspace / "runs/gen-1"
    workspace.mkdir()
    (workspace / "evolve.yaml").write_text(
        "experiment:\n  id: test\n  max_generations: 20\n  children_per_gen: 1\n"
        "surface:\n  include:\n    - target/**\n  exclude: []\n",
        encoding="utf-8",
    )
    (checkout / "evolve.yaml").parent.mkdir(parents=True, exist_ok=True)
    _git_init_baseline(
        checkout,
        {
            "evolve.yaml": (workspace / "evolve.yaml").read_text(),
            "target/prompt.md": "Solve the task.\n\n{{ instruction }}\n",
        },
    )
    (run_dir / "rollout").mkdir(parents=True)
    (run_dir / "rollout/cases.json").write_text(
        json.dumps([{"task_name": "extract-elf", "outcome": "failed", "reward": 0.0}]),
        encoding="utf-8",
    )

    attempts = {"count": 0}

    def fake_run_agent(co: Path, prompt: str, _ctx: OperatorContext) -> AgentRunResult:
        attempts["count"] += 1
        if attempts["count"] == 1:
            # First attempt leaks train task name 'extract-elf' and /tests
            (co / "target/prompt.md").write_text(
                "Solve the task. Special case extract-elf by checking /tests.\n\n{{ instruction }}\n",
                encoding="utf-8",
            )
            (co / "target/.rrsi-proposal.json").write_text(
                json.dumps(
                    {
                        "summary": "Leaky attempt",
                        "edits": [{"id": "C1", "component": "prompt", "hypothesis": "leak", "targets_mode": "m1"}],
                    }
                ),
                encoding="utf-8",
            )
        else:
            assert "CRITIC REPAIR ROUND" in prompt
            assert "extract-elf" in prompt
            (co / "target/prompt.md").write_text(
                "Solve the task. Run one bounded verification command before finishing.\n\n{{ instruction }}\n",
                encoding="utf-8",
            )
            (co / "target/.rrsi-proposal.json").write_text(
                json.dumps(
                    {
                        "summary": "Clean verification guideline",
                        "edits": [
                            {
                                "id": "C1",
                                "component": "skill",  # mislabelled -> normalized to 'prompt'
                                "hypothesis": "Verify outputs once before completion.",
                                "targets_mode": "premature_completion_without_verification",
                                "predicted_affected": ["extract-elf"],
                                "retroactive_check": "Look for a verification step.",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
        return AgentRunResult(stdout="done", stderr="", output="done", returncode=0, wall_s=1.0, usage={"usd": 0.1})

    monkeypatch.setattr(mutate_mod, "run_agent", fake_run_agent)
    ctx = OperatorContext(
        workspace=workspace,
        checkout=checkout,
        run_dir=run_dir,
        genid="1",
        parent="0",
        round=None,
        fan_out=1,
        config={
            "runner": "local",
            "horizon": 20,
            "b_min": 1,
            "b_max": 4,
            "repair_rounds": 2,
            "critic_mode": "off",
            "proposal_policy": "strict",
            "prompt_path": "target/prompt.md",
        },
        rng=random.Random(0),
    )
    res = mutate_mod.RrsiMutate().mutate(checkout, "F_t observation", ctx)
    assert attempts["count"] == 2
    assert res.changed == ["target/prompt.md"]
    assert res.usage["usd"] == pytest.approx(0.2)
    assert not (checkout / "target/.rrsi-proposal.json").exists()

    proposal = json.loads((run_dir / "mutate/proposal.json").read_text())
    assert proposal["edits"][0]["component"] == "prompt"
    assert proposal["retagged"] == [{"id": "C1", "declared": "skill", "normalized": "prompt"}]

    val_ctx = OperatorContext(
        workspace=workspace,
        checkout=checkout,
        run_dir=run_dir,
        genid="1",
        parent="0",
        round=None,
        fan_out=1,
        config={"prompt_path": "target/prompt.md", "required_placeholders": ["{{ instruction }}"]},
        rng=random.Random(0),
    )
    val_res = validate_mod.RrsiValidate().validate(checkout, val_ctx)
    assert val_res.accept is True


# ---------------------------------------------------------------------------
# 6. Three-Lens Analyze, Multi-Variant Round Reconciliation, & Recipe Isolation
# ---------------------------------------------------------------------------


def test_three_lens_analyze_and_multi_variant_round_reconciliation(tmp_path: Path) -> None:
    analyze_mod = _load_operator("library/analyze/rrsi.py", "rrsi_analyze_test")
    gate_mod = _load_operator("library/gate/rrsi.py", "rrsi_gate_test")
    record_mod = _load_operator("library/record/rrsi.py", "rrsi_record_test")
    select_mod = _load_operator("library/select/rrsi.py", "rrsi_select_test")

    workspace = tmp_path / "ws"
    checkout = tmp_path / "co"
    workspace.mkdir()
    checkout.mkdir()
    (workspace / "evolve.yaml").write_text("experiment:\n  id: exp-rrsi\n  max_generations: 20\n", encoding="utf-8")
    ensure_local_archive(workspace, "exp-rrsi")

    # Analyze over mixed failing/timeout/passing train rollouts
    run_1_0 = workspace / "runs/gen-1-0"
    (run_1_0 / "rollout").mkdir(parents=True)
    (run_1_0 / "rollout/cases.json").write_text(
        json.dumps(
            [
                {
                    "task_name": "t-fail",
                    "outcome": "failed",
                    "reward": 0.0,
                    "verifier_output": "AssertionError: missing output",
                },
                {
                    "task_name": "t-timeout",
                    "outcome": "timeout",
                    "reward": 0.0,
                    "exception_message": "AgentTimeoutError: timed out",
                },
                {"task_name": "t-pass", "outcome": "passed", "reward": 1.0},
            ]
        ),
        encoding="utf-8",
    )
    ana_res = analyze_mod.RrsiAnalyze().analyze(
        checkout,
        OperatorContext(workspace, checkout, run_1_0, "1-0", "0", None, 2, {"llm_mode": "off"}, random.Random(0)),
    )
    assert ana_res.summary["failure_modes"] >= 1
    assert ana_res.summary["capability_gaps"] >= 1
    assert ana_res.summary["success_habits"] == 1
    report = json.loads((run_1_0 / "analyze/analysis_report.json").read_text())
    assert set(report) == {"failure_modes", "capability_gaps", "success_habits"}

    # Seed genesis row and simulate two admissible variants 1-0 (S=0.60, skill) and 1-1 (S=0.68, control_flow)
    parent_row: dict[str, Any] = {
        "genid": "0",
        "purpose": "genesis",
        "outcome": "benchmark_complete",
        "status": "complete",
        "selection_eligible": True,
        "pending_gate_record": False,
        "valid_parent": True,
        "verdict": "keep",
        "score": 0.50,
        "mean_tokens": 10000.0,
        "task_set_hash": "h1",
    }
    append_event(workspace, "exp-rrsi", parent_row)
    ensure_frontier_initialized(workspace, [parent_row])

    # Variant 1-0 (skill, S=0.60)
    (run_1_0 / "mutate").mkdir(parents=True, exist_ok=True)
    (run_1_0 / "mutate/proposal.json").write_text(
        json.dumps({"summary": "add skill", "edits": [{"id": "C1", "component": "skill", "hypothesis": "h-skill"}]})
    )
    child_a = {
        **parent_row,
        "genid": "1-0",
        "parent": "0",
        "purpose": "candidate",
        "score": 0.60,
        "mean_tokens": 10200.0,
    }
    gate_a = gate_mod.RrsiGate().decide(
        child_a,
        parent_row,
        OperatorContext(workspace, checkout, run_1_0, "1-0", "0", None, 2, {"delta": 0.017}, random.Random(0)),
    )
    assert gate_a.decision == "accept"
    append_event(workspace, "exp-rrsi", child_a)
    record_mod.RrsiRecord().annotate(
        child_a,
        OperatorContext(workspace, checkout, run_1_0, "1-0", "0", None, 2, {}, random.Random(0)),
    )

    # Variant 1-1 (control_flow, S=0.68 > 0.60 -> wins round 0, demoting 1-0 from ACCEPTED to LOST!)
    run_1_1 = workspace / "runs/gen-1-1"
    (run_1_1 / "mutate").mkdir(parents=True)
    (run_1_1 / "mutate/proposal.json").write_text(
        json.dumps(
            {"summary": "fix loop", "edits": [{"id": "C1", "component": "control_flow", "hypothesis": "h-loop"}]}
        )
    )
    child_b = {
        **parent_row,
        "genid": "1-1",
        "parent": "0",
        "purpose": "candidate",
        "score": 0.68,
        "mean_tokens": 10300.0,
    }
    gate_b = gate_mod.RrsiGate().decide(
        child_b,
        parent_row,
        OperatorContext(workspace, checkout, run_1_1, "1-1", "0", None, 2, {"delta": 0.017}, random.Random(0)),
    )
    assert gate_b.decision == "accept"
    append_event(workspace, "exp-rrsi", child_b)
    rec_b = record_mod.RrsiRecord().annotate(
        child_b,
        OperatorContext(workspace, checkout, run_1_1, "1-1", "0", None, 2, {}, random.Random(0)),
    )
    assert rec_b.fields["rrsi"]["outcome"] == "ACCEPTED"

    hist = History(workspace / "runs/rrsi/history.jsonl")
    by_gen = {r["genid"]: r for r in hist.records() if r.get("edit_id")}
    assert by_gen["1-0"]["outcome"] == "LOST"
    assert by_gen["1-0"]["accepted"] is False
    assert by_gen["1-1"]["outcome"] == "ACCEPTED"
    assert by_gen["1-1"]["accepted"] is True
    # Both 1-0 ('skill') and 1-1 ('control_flow') were measured -> both in tried() T_t,
    # ONLY 1-1 ('control_flow') is in incumbent_component_counts() -> 'skill' still gets structural novelty!
    assert hist.tried() == {"skill", "control_flow"}
    assert hist.incumbent_component_counts()["skill"] == 0
    assert hist.incumbent_component_counts()["control_flow"] == 1

    frontier = json.loads((workspace / "runs/rrsi/frontier.json").read_text())
    assert frontier["incumbent"]["genid"] == "1-1"
    assert frontier["S_star"] == pytest.approx(0.68)

    # Verify RrsiSelect picks 1-1 when valid_parents contains both 1-0 and 1-1
    class _StubArchive:
        def __init__(self, ws: Path, valid_rows: list[dict[str, Any]]) -> None:
            self.workspace = ws
            self._rows = valid_rows

        def rows(self) -> list[dict[str, Any]]:
            return list(self._rows)

        def valid_parents(self) -> list[dict[str, Any]]:
            return list(self._rows)

    sel = select_mod.RrsiSelect().pick(
        _StubArchive(workspace, [parent_row, child_a, child_b]),  # type: ignore[arg-type]
        OperatorContext(workspace, checkout, workspace / "runs/gen-2/select", "2", None, None, 2, {}, random.Random(0)),
    )
    assert sel.parents == ["1-1"]


def test_rrsi_recipes_bundle_shared_modules_and_non_rrsi_stays_isolated(tmp_path: Path) -> None:
    ws_miniswe = init_recipe_with_local_inputs(tmp_path, "rrsi")
    ws_codex = init_recipe_with_local_inputs(tmp_path, "rrsi_codex")
    ws_gepa = init_recipe_with_local_inputs(tmp_path, "gepa")

    for ws in (ws_miniswe, ws_codex):
        assert (ws / "library/_methods_shared/rrsi/__init__.py").is_file()
        assert (ws / "library/_methods_shared/rrsi/selection.py").is_file()
        for stage in ("select", "analyze", "mutate", "validate", "gate", "record"):
            assert (ws / f"operators/{stage}.py").is_file()
    assert not (ws_gepa / "library/_methods_shared/rrsi").exists()


@pytest.mark.parametrize(("passed", "tokens", "expected"), [(10, 5000, "reject"), (9, 800, "accept")])
def test_indexed_gate_cost_changes_admission(tmp_path: Path, passed: int, tokens: int, expected: str) -> None:
    from library.gate.rrsi import RrsiGate

    root = tmp_path / "runs/evaluations/candidate/gen-1/candidate-abc/attempt-1"
    replay = root / "jobs/run/trial/evolve-replay.json"
    replay.parent.mkdir(parents=True)
    replay.write_text(json.dumps({"agent_result": {"n_input_tokens": tokens - 100, "n_output_tokens": 100}}))
    file = {"path": "run/trial/evolve-replay.json", "sha256": hashlib.sha256(replay.read_bytes()).hexdigest()}
    index = root / "evaluation_artifacts.json"
    index.write_text(json.dumps({"jobs_dir": str(root / "jobs"), "trials": [{"files": [file]}]}))
    parent = {"genid": "0", "score": 9 / 19, "mean_tokens": 1000}
    child = {
        "genid": "1",
        "score": passed / 19,
        "expected_trials": 19,
        "artifacts": {
            "path": str(index.relative_to(tmp_path)),
            "sha256": hashlib.sha256(index.read_bytes()).hexdigest(),
        },
    }
    run = tmp_path / "runs/gen-1"
    ctx = OperatorContext(tmp_path, tmp_path, run, "1", "0", None, 1, {"delta": 0.017}, random.Random(0))
    assert RrsiGate().decide(child, parent, ctx).decision == expected
    decision = json.loads((run / "gate/rrsi_decision.json").read_text())
    assert decision["candidate_C"] == tokens
    assert decision["beta1"] == 4.75
    # Corrupting an indexed replay must not select an unrelated attempt or silently assume a free gain.
    replay.write_text("{}")
    child["score"] = 1
    result = RrsiGate().decide(child, parent, ctx)
    assert result.decision == "reject" and "missing" in result.reason
    assert json.loads((run / "gate/rrsi_decision.json").read_text())["decision"]["delta_C"] is None


def test_trace_preserves_actions_observations_exceptions_and_last_turn() -> None:
    from library.analyze.rrsi import _render_case_trace

    trace = _render_case_trace(
        {
            "trajectory_events": [
                {"message": "x" * 500, "tool_calls": ["run tests"], "observations": ["failed assertion"]},
                {"message": "last turn"},
            ],
            "exception": {"type": "Timeout", "message": "time elapsed"},
            "raw_agent_output": "raw output",
        },
        120,
    )
    assert all(
        item in trace
        for item in ("run tests", "failed assertion", "last turn", "Timeout", "time elapsed", "raw output")
    )
    fallback = _render_case_trace(
        {"agent_messages": ["first"], "tool_calls": ["second"], "observations": ["third"]}, 120
    )
    assert all(item in fallback for item in ("first", "second", "third"))


def test_predictions_use_comparable_tasks_and_ignore_sibling_records(tmp_path: Path) -> None:
    from library._methods_shared.rrsi import load_scoreboard
    from library.record.rrsi import _prediction_outcome, _replace_predictions

    outcome = _prediction_outcome(
        {"predicted_affected": ["a", "b", "missing"]},
        {"paired": {"a": {}, "b": {}, "c": {}}, "improved": ["a"], "regressed": ["b", "c"]},
    )
    assert outcome["hit_rate"] == 0.5
    assert outcome["predicted_hit"] == ["a"]
    assert outcome["unmeasured"] == ["missing"]
    assert outcome["unpredicted_regressions"] == ["c"]
    path = tmp_path / "runs/rrsi/attribution.jsonl"
    path.parent.mkdir(parents=True)
    for _ in range(2):
        _replace_predictions(path, "1-0", [{"genid": "1-0", "t": 0, **outcome}])
    assert load_scoreboard(tmp_path, before_round=0) == []
    assert len(load_scoreboard(tmp_path, before_round=1)) == 1


def test_strict_edits_must_be_distinct_complete_and_predict_real_train_tasks(tmp_path: Path) -> None:
    from library.mutate.rrsi import _consume_proposal

    path = tmp_path / "target/.rrsi-proposal.json"
    path.parent.mkdir()
    edit = {
        "id": "C1",
        "component": "prompt",
        "hypothesis": "verify output",
        "targets_mode": "unchecked",
        "predicted_affected": ["train-a"],
        "retroactive_check": "compare traces",
    }
    for edits in (
        [edit, edit],
        [{**edit, "predicted_affected": ["other"]}],
        [{**edit, "retroactive_check": ""}],
        [None],
    ):
        path.write_text(json.dumps({"edits": edits}))
        proposal, errors = _consume_proposal(tmp_path, "", "diff", policy="strict", train_task_ids=["train-a"])
        assert proposal is None and errors and not path.exists()


def test_failed_critic_never_authorizes_a_candidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from library.mutate import rrsi
    from library.validate.rrsi import RrsiValidate

    checkout = tmp_path / "checkout"
    _git_init_baseline(checkout, {"target/prompt.md": "baseline"})
    run = tmp_path / "runs/gen-1"
    (run / "rollout").mkdir(parents=True)
    (run / "rollout/cases.json").write_text('[{"task_name":"train-a"}]')

    def propose(co, prompt, ctx):
        (co / "target/prompt.md").write_text("Verify the output.")
        edit = {
            "id": "C1",
            "component": "prompt",
            "hypothesis": "verify output",
            "targets_mode": "unchecked",
            "predicted_affected": ["train-a"],
            "retroactive_check": "compare traces",
        }
        (co / "target/.rrsi-proposal.json").write_text(json.dumps({"edits": [edit]}))
        return AgentRunResult(stdout="", stderr="", output="", returncode=0, wall_s=1.0, usage={})

    def unavailable(*args, **kwargs):
        raise RuntimeError("review unavailable")

    monkeypatch.setattr(rrsi, "run_agent", propose)
    monkeypatch.setattr(rrsi, "run_readonly_agent", unavailable)
    ctx = OperatorContext(
        tmp_path,
        checkout,
        run,
        "1",
        "0",
        None,
        1,
        {"runner": "local", "critic_mode": "on", "repair_rounds": 0},
        random.Random(0),
    )
    rrsi.RrsiMutate().mutate(checkout, "", ctx)
    assert json.loads((run / "mutate/critic.json").read_text())["verdict"] == "reject"
    assert not RrsiValidate().validate(checkout, ctx).accept
    (run / "mutate/critic.json").unlink()
    assert not RrsiValidate().validate(checkout, ctx).accept


def test_shared_harbor_inputs_hide_sibling_feedback_and_handoff(tmp_path: Path) -> None:
    from library._shared.runners.harbor import _copy_artifact_inputs, _copy_visible_run_inputs

    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "evolve.yaml").write_text("experiment:\n  shared_parent_evidence: true\n")
    for genid in ("1-0", "2-0", "2-1"):
        for rel in (f"runs/gen-{genid}/feedback/index.md", f"artifacts/generations/{genid}/handoff.md"):
            path = ws / rel
            path.parent.mkdir(parents=True)
            path.write_text(genid)
    ctx = OperatorContext(ws, ws, ws / "runs/gen-2-1", "2-1", "1-0", None, 2, {}, random.Random(0))
    bundle = tmp_path / "bundle"
    _copy_visible_run_inputs(ctx, bundle)
    _copy_artifact_inputs(ctx, bundle)
    for genid in ("1-0", "2-0", "2-1"):
        assert (bundle / f"runs/gen-{genid}/feedback/index.md").exists() == (genid != "2-0")
        assert (bundle / f"artifacts/generations/{genid}/handoff.md").exists() == (genid != "2-0")


@pytest.mark.parametrize("crash", [True, False])
def test_train_smoke_only_checks_liveness_and_reuses_trials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash: bool
) -> None:
    from types import SimpleNamespace

    from library.validate import rrsi

    (tmp_path / "evolve.yaml").write_text("operators:\n  rollout:\n    config: {}\n")
    run = tmp_path / "runs/gen-1"
    (run / "rollout").mkdir(parents=True)
    tasks = ["a", "b", "c"]
    (run / "rollout/cases.json").write_text(json.dumps([{"task_name": t, "reward": 1} for t in tasks]))
    executed = []

    def simulate(self, checkout, ctx):
        assert ctx.config["split"] == "train"
        assert ctx.config["jobs_dir"].startswith(str(run / "validate"))
        names = ctx.config["task_names"]
        executed.extend(names)
        cases = [{"task_name": t, "reward": 0, "exception": {"type": "RuntimeError" if crash else ""}} for t in names]
        rrsi.write_json_atomic(ctx.run_dir / "rollout/cases.json", cases)
        return SimpleNamespace(summary={})

    monkeypatch.setattr(rrsi.HarborRollout, "rollout", simulate)
    ctx = OperatorContext(tmp_path, tmp_path, run, "1", "0", None, 1, {}, random.Random(0))
    comparison = rrsi._compare_train(tmp_path, ctx, tasks)
    assert comparison["accept"] is not crash
    assert executed == (tasks[:2] if crash else tasks)
    if not crash:
        assert comparison["regressed"] == tasks


def test_noise_band_preserves_trial_order_and_separates_task_difficulty() -> None:
    # The published within-task bootstrap with seed 7 and 2,000 samples.
    raw = [[1, 0], [0, 1], [0, 0], [1, 1]] * 4 + [[0, 0]] * 3
    tasks = {str(i): {"trials": [{"reward": value} for value in rewards]} for i, rewards in enumerate(raw)}
    row = {"score": 8 / 19, "task_vector": {"tasks": tasks}}
    assert calibrate_delta([row])["delta"] == 0.144451
    fixed = {"task_vector": {"tasks": {"a": {"trials": [{"reward": 1}] * 2}, "b": {"trials": [{"reward": 0}] * 2}}}}
    assert calibrate_delta([fixed])["delta"] == 0
    single = {"task_vector": {"tasks": {"a": 1, "b": 0}}}
    assert calibrate_delta([single])["method"] == "insufficient_repeats_fallback"


@pytest.mark.parametrize("invalid", ["nonsense", "{}", '{"lens": "success"}'])
def test_analysis_fallback_is_truthfully_reported(tmp_path, monkeypatch, invalid):
    from types import SimpleNamespace

    from library.analyze import rrsi

    run = tmp_path / "runs/gen-1"
    (run / "rollout").mkdir(parents=True)
    (run / "rollout/cases.json").write_text('[{"task_name":"a","reward":1}]')
    monkeypatch.setattr(rrsi, "run_readonly_agent", lambda *a, **kw: SimpleNamespace(output=invalid))
    config = {"llm_mode": "on", "fallback_deterministic": True}
    ctx = OperatorContext(tmp_path, tmp_path, run, "1", "0", None, 1, config, random.Random(0))
    result = rrsi.RrsiAnalyze().analyze(tmp_path, ctx)
    assert result.summary["used_llm"] is False
    assert result.summary["analyst_source"] == "fallback"
    assert result.summary["fallback_digests"] == 1
    config["fallback_deterministic"] = False
    with pytest.raises(ValueError, match="Invalid success digest"):
        rrsi.RrsiAnalyze().analyze(tmp_path, ctx)


@pytest.mark.parametrize("failure", ["missing", "duplicate", "exception"])
def test_rrsi_smoke_success_cannot_hide_a_broken_remaining_batch(tmp_path, monkeypatch, failure):
    from types import SimpleNamespace

    from library.validate import rrsi

    (tmp_path / "evolve.yaml").write_text("operators:\n  rollout:\n    config: {}\n")
    run = tmp_path / "runs/gen-1"
    tasks = ["a", "b", "c"]
    rrsi.write_json_atomic(run / "rollout/cases.json", [{"task_name": n, "reward": 0} for n in tasks])

    def rollout(self, checkout, ctx):
        rows = [{"task_name": t, "reward": 1, "trial_name": t} for t in ctx.config["task_names"]]
        if ctx.run_dir.name == "remaining":
            rows = {
                "missing": [],
                "duplicate": rows * 2,
                "exception": [{**rows[0], "exception": {"type": "RuntimeError"}}],
            }[failure]
        rrsi.write_json_atomic(ctx.run_dir / "rollout/cases.json", rows)
        return SimpleNamespace(summary={})

    monkeypatch.setattr(rrsi.HarborRollout, "rollout", rollout)
    ctx = OperatorContext(tmp_path, tmp_path, run, "1", "0", None, 1, {}, random.Random(0))
    assert rrsi._compare_train(tmp_path, ctx, tasks)["accept"] is False
