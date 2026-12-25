"""Measure complete pairs using the same Train tasks and attempt counts as rollout."""

import json
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from statistics import mean

from evolve.config import load_config, operator_blocks, operator_runtime_config
from evolve.splits import load_manifest, selected_task_names
from library._shared.harbor import HarborRollout


def save(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def read(path: Path, default=None):
    return json.loads(path.read_text()) if path.is_file() else default


def train_cases(checkout, path):
    """Honor the benchmark deadline rule while keeping raw logs unmodified."""
    cases = read(path, [])
    if load_config(checkout / "evolve.yaml").get("evaluator", {}).get("benchmark_timeout_is_zero"):
        for case in cases:
            if (
                (case.get("exception") or {}).get("type") == "AgentTimeoutError"
                and case.get("outcome") in {"agent_error", "failed"}
                and case.get("reward") in (None, 0)
            ):
                case.update(reward=0.0, outcome="failed", scored_timeout=True)
    return cases


def execution_failed(cases):
    return any((case.get("exception") or {}).get("type") and not case.get("scored_timeout") for case in cases)


def rates(cases, tasks, attempts):
    """Return None for missing trials, wrong membership, infrastructure failures or duplicates."""
    if execution_failed(cases):
        return None
    scores = defaultdict(list)
    seen = set()
    for case in cases:
        name = case.get("task_name")
        trial = case.get("trial_name")
        if (name, trial) in seen or (attempts > 1 and not trial):
            return None
        seen.add((name, trial))
        value = case.get("reward")
        if case.get("outcome") in {"infra_error", "incomplete", "agent_error"}:
            return None
        if type(value) not in (int, float) or not 0 <= value <= 1:
            return None
        scores[name].append(value)
    if not tasks or set(scores) != set(tasks) or any(len(v) != attempts for v in scores.values()):
        return None
    return {name: mean(scores[name]) for name in sorted(scores)}


def training_batch(checkout, ctx):
    cfg = operator_runtime_config(operator_blocks(checkout), "rollout")
    cases = train_cases(checkout, ctx.run_dir / "rollout/cases.json")
    names = selected_task_names(load_manifest(ctx.workspace / "evaluator/splits.json"), "train")
    attempts = int(cfg.get("n_attempts", 1))
    before = rates(cases, names, attempts)
    if before is None:
        raise ValueError("Expected one complete parent batch over the entire Train split")
    return cases, before, attempts


def replay(checkout, ctx, root, names, attempts):
    cfg = operator_runtime_config(operator_blocks(checkout), "rollout")
    names = sorted(names)
    if not names or not set(names) <= set(
        selected_task_names(load_manifest(ctx.workspace / "evaluator/splits.json"), "train")
    ):
        raise ValueError("Replay requires a nonempty selection of Train tasks")
    cfg.update(
        split="train",
        task_names=names,
        budget_tasks=len(names),
        n_attempts=attempts,
        jobs_dir=str(root / "jobs"),
        reuse_completed=False,
        skip_perfect_score=False,
    )
    trial_ctx = replace(ctx, checkout=checkout, run_dir=root, config=cfg)
    result = HarborRollout().rollout(checkout, trial_ctx)
    save(root / "rollout/summary.json", result.summary)
    cases = train_cases(checkout, root / "rollout/cases.json")
    return cases, rates(cases, names, attempts)


def paired_train(checkout, ctx):
    _, before, attempts = training_batch(checkout, ctx)
    root = ctx.run_dir / "validate"
    cases, after = replay(checkout, ctx, root, before, attempts)
    save(root / "train.json", {"parent": before, "child": after, "attempts": attempts})
    return before, after, cases


def gate_rates(row):
    """Only use canonical measured rewards, never impute missing repetitions."""
    if not row or row.get("selection_eligible") is not True or row.get("outcome") != "benchmark_complete":
        return None
    tasks = (row.get("task_vector") or {}).get("tasks", {})
    expected = row.get("expected_trials")
    if not tasks or not expected or expected % len(tasks):
        return None
    by_task = {}
    for name, item in tasks.items():
        trials = item.get("trials", [])
        if len(trials) != expected // len(tasks) or {t.get("trial") for t in trials} != set(range(len(trials))):
            return None
        for trial in trials:
            timeout = trial.get("status") == "timeout" and trial.get("owner") in {
                "benchmark_agent",
                "benchmark_verifier",
            }
            reward = trial.get("reward")
            if (
                (trial.get("status") != "benchmark_complete" and not timeout)
                or type(reward) not in (int, float)
                or not 0 <= reward <= 1
            ):
                return None
        by_task[name] = mean(t["reward"] for t in trials)
    return by_task


def paired_gate(parent, child):
    if not parent or not parent.get("task_set_hash") or parent["task_set_hash"] != child.get("task_set_hash"):
        return None
    before, after = gate_rates(parent), gate_rates(child)
    if (
        not before
        or not after
        or before.keys() != after.keys()
        or parent["expected_trials"] != child["expected_trials"]
    ):
        return None
    return before, after
