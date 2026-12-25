"""Noise band calibration and empirical token-cost extraction for RRSI.

Implements ``rrsi/calibrate.py`` and ``rrsi/evaluate.py`` semantics over RSIHub
evaluation records and Harbor replay envelopes:
- ``bootstrap_se`` / ``calibrate_delta`` estimate ``delta = z * sd(null Delta S)``
  from the base evaluation ``gen/0`` when ``delta`` is not fixed in config.
- ``extract_eval_cost`` computes mean policy tokens per non-exception trial
  ``C = mean(n_input_tokens + n_output_tokens)`` from ``evolve-replay.json``
  artifacts, falling back gracefully when token counts are absent.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import statistics as st
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def relative_cost_change(cand_cost: float | None, inc_cost: float | None) -> float:
    """Return ``Delta C = (C' - C_t) / C_t``; ``0.0`` when either side lacks positive cost."""
    if cand_cost is None or inc_cost is None or cand_cost <= 0 or inc_cost <= 0:
        return 0.0
    return (float(cand_cost) - float(inc_cost)) / float(inc_cost)


def per_task_rewards_from_row(row: Mapping[str, Any]) -> dict[str, list[float]]:
    """Extract ``{task_id: [reward, ...]}`` from an RSIHub archive row."""
    per_task: dict[str, list[float]] = {}
    task_vector = row.get("task_vector")
    if isinstance(task_vector, Mapping):
        tasks = task_vector.get("tasks")
        if isinstance(tasks, Mapping):
            # Preserve evaluation order so seeded draws match the reference bootstrap.
            for task_name, entry in tasks.items():
                if isinstance(entry, Mapping) and isinstance(entry.get("trials"), list):
                    rewards: list[float] = []
                    for trial in entry["trials"]:
                        if (
                            isinstance(trial, Mapping)
                            and isinstance(trial.get("reward"), (int, float))
                            and not isinstance(trial.get("reward"), bool)
                        ):
                            rewards.append(float(trial["reward"]))
                        else:
                            rewards.append(0.0)
                    if rewards:
                        per_task[str(task_name)] = rewards
                elif isinstance(entry, (int, float)) and not isinstance(entry, bool):
                    per_task[str(task_name)] = [float(entry)]
    if per_task:
        return per_task

    trials = row.get("trials")
    if isinstance(trials, list):
        for trial in trials:
            if not isinstance(trial, Mapping):
                continue
            task_id = str(trial.get("task_id") or trial.get("task_name") or "").strip()
            if not task_id:
                continue
            reward = trial.get("reward")
            val = float(reward) if isinstance(reward, (int, float)) and not isinstance(reward, bool) else 0.0
            per_task.setdefault(task_id, []).append(val)
    return per_task


def bootstrap_se(
    per_task_rewards: Mapping[str, list[float]],
    *,
    reps: int = 2000,
    seed: int = 7,
) -> tuple[float, str]:
    """Estimate ``se(S_hat)`` from base evaluation trial rewards.

    Only within-task replication measures run noise on a fixed benchmark.
    """
    tasks = [list(rewards) for rewards in per_task_rewards.values() if rewards]
    if not tasks:
        return 0.0, "empty"
    if any(len(rewards) < 2 for rewards in tasks):
        return 0.0, "insufficient_repeats"
    rng = random.Random(seed)
    estimates = []
    size = sum(map(len, tasks))
    for _ in range(max(10, reps)):
        total = sum(rewards[rng.randrange(len(rewards))] for rewards in tasks for _ in rewards)
        estimates.append(total / size)
    return st.pstdev(estimates), "within_task_trial_bootstrap"


def calibrate_delta(
    base_rows: list[Mapping[str, Any]],
    *,
    z: float = 2.0,
    reps: int = 2000,
    seed: int = 7,
    fallback_delta: float = 0.017,
) -> dict[str, Any]:
    """Calibrate noise band ``delta = z * sd(null Delta S)`` from one or more base evaluations."""
    if not base_rows:
        return {
            "delta": round(float(fallback_delta), 6),
            "z": float(z),
            "sd_null": round(float(fallback_delta) / max(float(z), 1e-9), 6),
            "method": "fallback_default",
            "n_evals": 0,
        }

    scores = [
        float(row["score"])
        for row in base_rows
        if isinstance(row.get("score"), (int, float)) and not isinstance(row.get("score"), bool)
    ]
    if len(scores) >= 2:
        sd_rep = st.stdev(scores) * math.sqrt(2.0)
        if sd_rep > 0:
            return {
                "delta": round(float(z) * sd_rep, 6),
                "z": float(z),
                "sd_null": round(sd_rep, 6),
                "method": "repeated_base_evaluations",
                "n_evals": len(scores),
                "S_base": round(scores[0], 6),
            }

    pooled: dict[str, list[float]] = {}
    for row in base_rows:
        for task_id, rewards in per_task_rewards_from_row(row).items():
            pooled.setdefault(task_id, []).extend(rewards)

    se, boot_method = bootstrap_se(pooled, reps=reps, seed=seed)
    sd_boot = math.sqrt(2.0 * len(base_rows)) * se
    measured = boot_method == "within_task_trial_bootstrap"
    delta = round(float(z) * sd_boot, 6) if measured else round(float(fallback_delta), 6)
    method = boot_method if measured else f"{boot_method}_fallback"
    return {
        "delta": delta,
        "z": float(z),
        "sd_null": round(sd_boot, 6),
        "se_bootstrap": round(se, 6),
        "method": method,
        "n_evals": len(base_rows),
        "n_tasks": len(pooled),
        "S_base": round(scores[0], 6) if scores else 0.0,
    }


def _read_artifact(path: Path, digest: object = None) -> dict[str, Any] | None:
    try:
        data = path.read_bytes()
        if digest and hashlib.sha256(data).hexdigest() != digest:
            return None
        payload = json.loads(data)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _tokens_from_replay_envelope(payload: Mapping[str, Any]) -> float | None:
    agent_result = payload.get("agent_result")
    if not isinstance(agent_result, dict):
        return None
    inp = agent_result.get("n_input_tokens")
    out = agent_result.get("n_output_tokens")
    n_in = float(inp) if isinstance(inp, (int, float)) and not isinstance(inp, bool) else 0.0
    n_out = float(out) if isinstance(out, (int, float)) and not isinstance(out, bool) else 0.0
    total = n_in + n_out
    return total if total > 0 else None


def _tokens_from_artifact_index(workspace: Path, index_path: Path, digest: object = None) -> float | None:
    payload = _read_artifact(index_path, digest)
    if not payload or not isinstance(payload.get("trials"), list):
        return None
    jobs_dir = workspace / str(payload["jobs_dir"]) if payload.get("jobs_dir") else index_path.parent
    samples = []
    for trial in payload["trials"]:
        if not isinstance(trial, dict):
            return None
        replay = None
        for entry in trial.get("files") or []:
            file = entry if isinstance(entry, dict) else {"path": entry}
            rel = file.get("path")
            if isinstance(rel, str) and Path(rel).name == "evolve-replay.json":
                path = jobs_dir / rel
                if not path.exists():
                    path = index_path.parent / rel
                replay = _read_artifact(path, file.get("sha256"))
                break
        else:
            # Older indices listed trial names without a file inventory.
            if trial.get("trial_name"):
                replay = _read_artifact(jobs_dir / trial["trial_name"] / "evolve-replay.json")
        if replay is None:
            return None
        if replay.get("exception_info"):
            continue
        tokens = _tokens_from_replay_envelope(replay)
        if tokens is not None:
            samples.append(tokens)
    return st.mean(samples) if samples else None


def extract_eval_cost(
    workspace: Path,
    row: Mapping[str, Any],
    *,
    cost_metric: str = "auto",
) -> tuple[float | None, str]:
    """Extract empirical per-trial cost ``C`` for an archive row.

    Order under ``cost_metric='auto'`` or ``'tokens'``:
    1. Explicit ``row['mean_tokens']`` or ``row['rrsi']['C']`` (for unit tests / cached rows).
    2. Mean ``n_input_tokens + n_output_tokens`` across non-exception trials from
       ``evaluation_artifacts.json`` / ``evolve-replay.json``.
    3. Under ``cost_metric='usd'``, uses ``row['cost_usd']`` when positive.
    """
    mode = str(cost_metric or "auto").strip().lower()
    if mode in {"auto", "tokens"}:
        direct = row.get("mean_tokens")
        if isinstance(direct, (int, float)) and not isinstance(direct, bool) and float(direct) > 0:
            return float(direct), "mean_tokens"
        rrsi_meta = row.get("rrsi")
        if isinstance(rrsi_meta, Mapping):
            cached = rrsi_meta.get("C")
            if isinstance(cached, (int, float)) and not isinstance(cached, bool) and float(cached) > 0:
                return float(cached), "rrsi_cached_tokens"

        artifacts = row.get("artifacts") or row.get("eval_artifacts")
        digest = None
        if isinstance(artifacts, Mapping):
            digest = artifacts.get("sha256")
            artifacts = (
                artifacts.get("path") or artifacts.get("evaluation_artifacts") or artifacts.get("artifact_index")
            )
        if isinstance(artifacts, str) and artifacts:
            index = workspace / artifacts
            if index.is_dir():
                index /= "evaluation_artifacts.json"
        else:
            # Do not search other attempts, siblings or evaluation purposes.
            genid = str(row.get("genid") or "")
            root = workspace / "runs" / "evaluations"
            index = root / f"gen-{genid}" / "evaluation_artifacts.json"
            if genid == "0" and not index.is_file():
                index = root / "genesis" / "evaluation_artifacts.json"
        tokens = _tokens_from_artifact_index(workspace, index, digest)
        if tokens is not None:
            return tokens, "harbor_replay_tokens"

        if mode == "tokens":
            return None, "missing_tokens"

    if mode == "usd":
        usd = row.get("cost_usd")
        if isinstance(usd, (int, float)) and not isinstance(usd, bool) and float(usd) > 0:
            return float(usd), "cost_usd"

    return None, "unavailable"
