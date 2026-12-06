"""Build and execute Harbor rollout commands."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from evolve.frozen.interfaces import OperatorContext, RolloutResult
from evolve.splits import harbor_task_pattern, select_dataset_tasks

from .evidence import _PROXY_ENV, _canonical_task_name, _load_eval_env, _redact


def _jobs_root(ctx: OperatorContext) -> Path:
    configured = ctx.config.get("jobs_dir") or os.environ.get("EVOLVE_ROLLOUT_JOBS_DIR")
    return Path(str(configured)).expanduser() if configured else ctx.workspace / "runs" / "harbor-rollouts"


_OUTCOME_ORDER = ("failed", "agent_error", "infra_error", "incomplete", "passed")
SKILL_DRAFTS_CONTAINER_DIR = "/logs/agent/skill-drafts"
_MAX_SKILL_DRAFT_FILES = 32
_MAX_SKILL_DRAFT_BYTES = 8_192
_MAX_SKILL_DRAFT_TOTAL_BYTES = 65_536


def _safe_slug(value: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip(".-_")
    return cleaned[:80] or fallback


def _trial_task_name(trial_dir: Path) -> str:
    result_path = trial_dir / "result.json"
    if result_path.is_file() and not result_path.is_symlink():
        try:
            payload = json.loads(result_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("task_name"), str) and payload["task_name"].strip():
            return payload["task_name"].strip()
    return trial_dir.name.split("__", 1)[0]


def _collect_skill_drafts(
    jobs_dir: Path,
    destination: Path,
    *,
    max_files: int = _MAX_SKILL_DRAFT_FILES,
    max_file_bytes: int = _MAX_SKILL_DRAFT_BYTES,
    max_total_bytes: int = _MAX_SKILL_DRAFT_TOTAL_BYTES,
) -> list[dict[str, Any]]:
    """Harvest redacted, bounded solver skill drafts from Harbor /logs/agent/skill-drafts."""
    if destination.is_symlink():
        destination.unlink()
    elif destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True, exist_ok=True)
    if not jobs_dir.is_dir():
        return []

    collected: list[dict[str, Any]] = []
    used_names: set[str] = set()
    total_bytes = 0

    for drafts_dir in sorted(jobs_dir.glob("*/*/agent/skill-drafts")):
        if len(collected) >= max_files or total_bytes >= max_total_bytes:
            break
        if drafts_dir.is_symlink() or not drafts_dir.is_dir():
            continue
        drafts_root = drafts_dir.resolve()
        trial_dir = drafts_dir.parent.parent
        trial_name = trial_dir.name
        task_name = _trial_task_name(trial_dir)
        for path in sorted(drafts_dir.glob("*.md")):
            if len(collected) >= max_files or total_bytes >= max_total_bytes:
                break
            if path.is_symlink() or not path.is_file():
                continue
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved.parent != drafts_root:
                continue
            try:
                raw_text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            redacted = _redact(raw_text).strip()
            if not redacted:
                continue
            encoded = (redacted + "\n").encode("utf-8")
            remaining = max_total_bytes - total_bytes
            budget = min(max_file_bytes, remaining)
            if budget <= 0:
                break
            truncated = len(encoded) > budget
            if truncated:
                clipped = encoded[:budget].decode("utf-8", errors="ignore").rstrip()
                if not clipped:
                    continue
                encoded = (clipped + "\n").encode("utf-8")
            base_name = f"{_safe_slug(trial_name, 'trial')}__{_safe_slug(path.stem, 'draft')}"
            filename = f"{base_name}.md"
            suffix = 2
            while filename in used_names:
                filename = f"{base_name}-{suffix}.md"
                suffix += 1
            used_names.add(filename)
            target_path = destination / filename
            target_path.write_bytes(encoded)
            total_bytes += len(encoded)
            collected.append(
                {
                    "file": f"rollout/skill-drafts/{filename}",
                    "task_name": task_name,
                    "trial_name": trial_name,
                    "draft_name": path.stem,
                    "bytes": len(encoded),
                    "truncated": truncated,
                }
            )
    return collected


def _positive_int(value: object, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, parsed)


def _nonnegative_int(value: object, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, parsed)


def _configured_max_retries(config: Mapping[str, Any], eval_env: Mapping[str, str]) -> int:
    value = config["max_retries"] if "max_retries" in config else eval_env.get("EVOLVE_HARBOR_MAX_RETRIES")
    return _nonnegative_int(value, 0)


def _float_value(value: object, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _cancel_grace() -> float:
    try:
        outer = float(os.environ.get("EVOLVE_OPERATOR_TIMEOUT_S", ""))
    except ValueError:
        return 30.0
    return min(30.0, max(0.1, outer * 0.25))


def _run_timeout() -> float | None:
    try:
        outer = float(os.environ.get("EVOLVE_OPERATOR_TIMEOUT_S", ""))
    except ValueError:
        return None
    return max(0.1, outer - _cancel_grace() - min(1.0, outer * 0.05))


def _reset_directory(path: Path) -> None:
    if path.exists() and any(path.iterdir()):
        raise RuntimeError("Harbor job directory already contains evidence; use explicit recovery or a new generation")
    path.mkdir(parents=True, exist_ok=True)


def _batch_command(
    base_command: list[str],
    *,
    jobs_dir: Path,
    n_concurrent: int,
    budget_tasks: int,
    task_selectors: list[str],
    include_task: object = None,
) -> list[str]:
    command = [
        *base_command,
        "--jobs-dir",
        str(jobs_dir),
        "-n",
        str(min(n_concurrent, budget_tasks)),
        "--n-tasks",
        str(budget_tasks),
    ]
    if task_selectors:
        for task_name in task_selectors:
            command.extend(["--include-task-name", harbor_task_pattern(task_name)])
    elif include_task:
        command.extend(["--include-task-name", str(include_task)])
    return command


def _append_agent_env(command: list[str], checkout: Path, config: dict[str, Any]) -> None:
    for override, lower, upper in _PROXY_ENV:
        value = os.environ.get(override) or os.environ.get(lower) or os.environ.get(upper)
        if value:
            for key in (lower, upper):
                command.extend(["--ae", f"{key}={value}", "--ve", f"{key}={value}"])
    values = _load_eval_env(checkout)
    agent_env = checkout / "evaluator" / "agent.env"
    if agent_env.is_file():
        for line in agent_env.read_text().splitlines():
            if line.strip() and not line.lstrip().startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value
    configured = config.get("agent_env")
    if isinstance(configured, dict):
        values.update({str(key): str(value) for key, value in configured.items()})
    for key, value in values.items():
        if key.startswith("EVOLVE_HARBOR_") or key.startswith("EVOLVE_EVALUATOR_"):
            continue
        command.extend(["--ae", f"{key}={value}"])


def _trial_stop_reason(jobs_dir: Path, limits: Mapping[str, int]) -> dict[str, Any] | None:
    counts = {"errors": 0, "failures": 0}
    for path in jobs_dir.glob("*/*/result.json"):
        try:
            result = json.loads(path.read_text())
        except (OSError, ValueError):
            continue  # Harbor may be in the middle of writing this result.
        if not isinstance(result, dict) or not result.get("finished_at"):
            continue
        if result.get("exception_info"):
            counts["errors"] += 1
        verifier = result.get("verifier_result") or {}
        rewards = verifier.get("rewards") if isinstance(verifier, dict) else None
        # Only an explicit zero reward counts; missing scores are not zero.
        if (
            isinstance(rewards, dict)
            and rewards
            and all(
                isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0
                for value in rewards.values()
            )
        ):
            counts["failures"] += 1
    reached = [name for name, limit in limits.items() if counts[name] >= limit]
    return {"reached": reached, "counts": counts, "limits": dict(limits)} if reached else None


def _run_harbor(
    command: list[str],
    checkout: Path,
    log_path: Path,
    env: dict[str, str],
    *,
    jobs_dir: Path | None = None,
    stop_limits: Mapping[str, int] | None = None,
) -> int:
    limits = dict(stop_limits or {})
    if limits and (
        jobs_dir is None
        or any(
            key not in {"errors", "failures"} or type(value) is not int or value < 1 for key, value in limits.items()
        )
    ):
        raise ValueError("trial stop limits require a jobs directory and positive error/failure counts")
    start = time.monotonic()
    timeout = _run_timeout()
    cancel_path = log_path.with_suffix(".cancel")
    status_path = log_path.with_suffix(".status.json")
    log_path.parent.mkdir(parents=True, exist_ok=True)

    def status(phase: str, **fields: Any) -> None:
        temporary = status_path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"schema_version": 1, "status": phase, **fields}) + "\n")
        temporary.chmod(0o600)
        temporary.replace(status_path)

    if cancel_path.exists():
        status("cancelled", launched=False)
        return 130
    status("starting")
    process = subprocess.Popen(
        command,
        cwd=checkout,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        bufsize=1,
        umask=0o077,
    )
    status("running", pid=process.pid)
    with log_path.open("w") as log:
        log_path.chmod(0o600)

        def consume_output() -> None:
            assert process.stdout is not None
            for line in process.stdout:
                redacted = _redact(line)
                log.write(redacted)
                log.flush()
                if os.environ.get("EVOLVE_LIVE_OUTPUT") == "1":
                    print(redacted, end="", flush=True)

        reader = threading.Thread(target=consume_output, daemon=True)
        reader.start()
        reason = None
        stop_evidence = None
        forced = False
        try:
            while process.poll() is None:
                if limits and jobs_dir is not None:
                    stop_evidence = _trial_stop_reason(jobs_dir, limits)
                    if stop_evidence:
                        reason = "trial_limit"
                        break
                if cancel_path.exists():
                    reason = "cancelled"
                    break
                if timeout is not None and time.monotonic() - start >= timeout:
                    reason = "timed_out"
                    break
                try:
                    process.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if process.poll() is None:
                status("cancelling", pid=process.pid, reason=reason or "interrupted")
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=_cancel_grace())
                except subprocess.TimeoutExpired:
                    forced = True
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
            reader.join(timeout=5)
            if reader.is_alive():
                raise RuntimeError("Harbor output stream remained open after process exit; inspect descendants")
            log.write(f"\nwall_s={time.monotonic() - start:.3f}\n")
            status(
                reason or ("completed" if process.returncode == 0 else "failed"),
                returncode=process.returncode,
                forced_termination=forced,
                stop_evidence=stop_evidence,
            )
    assert process.returncode is not None
    return {"cancelled": 130, "timed_out": 124, "trial_limit": 125}.get(reason, process.returncode)


def _select_epoch_shuffle_tasks(
    all_train: list[str],
    budget_tasks: int,
    *,
    seed: object,
    batch_index: int,
) -> list[str]:
    """Deterministic epoch-shuffled non-overlapping minibatch sampler (GEPA EpochShuffledBatchSampler)."""
    n_tasks = len(all_train)
    if n_tasks == 0:
        return []
    effective_budget = min(max(1, budget_tasks), n_tasks)
    epoch_cache: dict[int, list[str]] = {}

    def _epoch_order(epoch: int) -> list[str]:
        if epoch not in epoch_cache:
            epoch_cache[epoch] = sorted(
                all_train,
                key=lambda name: hashlib.sha256(f"{seed}:epoch:{epoch}\0{name}".encode()).hexdigest(),
            )
        return epoch_cache[epoch]

    position = max(0, batch_index) * effective_budget
    selected: list[str] = []
    seen: set[str] = set()
    while len(selected) < effective_budget:
        epoch, offset = divmod(position, n_tasks)
        task_name = _epoch_order(epoch)[offset]
        position += 1
        if task_name in seen:
            continue
        seen.add(task_name)
        selected.append(task_name)
    return selected


def _resolve_epoch_batch_index(jobs_root: Path, genid: str, attempt: int) -> int:
    """Persistently advance epoch_shuffle batch indices across generations and resamples."""
    cursor_path = jobs_root / "epoch-cursor.json"
    state: dict[str, Any] = {"next_batch_index": 0, "gen_starts": {}}
    if cursor_path.is_file():
        try:
            loaded = json.loads(cursor_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            loaded = None
        if isinstance(loaded, dict):
            if isinstance(loaded.get("next_batch_index"), int) and not isinstance(loaded.get("next_batch_index"), bool):
                state["next_batch_index"] = max(0, loaded["next_batch_index"])
            if isinstance(loaded.get("gen_starts"), dict):
                state["gen_starts"] = {
                    str(k): max(0, int(v))
                    for k, v in loaded["gen_starts"].items()
                    if isinstance(v, int) and not isinstance(v, bool)
                }
    gen_key = str(genid)
    gen_starts = state["gen_starts"]
    if gen_key in gen_starts:
        start_index = gen_starts[gen_key]
    else:
        start_index = state["next_batch_index"]
        gen_starts[gen_key] = start_index
    batch_index = start_index + max(0, attempt)
    state["next_batch_index"] = max(state["next_batch_index"], batch_index + 1)
    cursor_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cursor_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp_path.replace(cursor_path)
    return batch_index


def _fallback_epoch_batch_index(sampling_key: str) -> int:
    tail = sampling_key.rsplit(":", 1)[-1]
    digits = "".join(ch for ch in tail if ch.isdigit())
    if digits:
        return max(0, int(digits) - 1)
    return 0


def _select_train_tasks(
    manifest_path: Path,
    dataset: str,
    budget_tasks: int,
    requested: object = None,
    *,
    sampling: str = "head",
    sampling_key: str = "0",
    seed: object = 0,
    batch_index: int | None = None,
) -> list[str]:
    """Resolve a bounded train batch, optionally preserving an exact prior batch."""
    all_train, _ = select_dataset_tasks(manifest_path, dataset, "train", limit=None)
    if requested is None:
        if sampling == "head":
            ordered = all_train
        elif sampling == "generation_shuffle":
            ordered = sorted(
                all_train,
                key=lambda name: hashlib.sha256(f"{sampling_key}\0{name}".encode()).hexdigest(),
            )
        elif sampling == "epoch_shuffle":
            effective_index = _fallback_epoch_batch_index(sampling_key) if batch_index is None else batch_index
            return _select_epoch_shuffle_tasks(
                all_train,
                budget_tasks,
                seed=seed,
                batch_index=effective_index,
            )
        else:
            raise ValueError("task_sampling must be 'head', 'generation_shuffle', or 'epoch_shuffle'")
        return ordered[:budget_tasks]
    if (
        not isinstance(requested, list)
        or not requested
        or not all(isinstance(item, str) and item for item in requested)
    ):
        raise ValueError("task_names must be a non-empty list of task names")
    normalized: list[str] = []
    unknown: list[str] = []
    for name in requested:
        canonical = _canonical_task_name(name, all_train)
        if canonical is None:
            unknown.append(name)
        else:
            normalized.append(canonical)
    if unknown:
        raise ValueError("task_names must come from the frozen train split: " + ", ".join(unknown))
    if len(set(normalized)) != len(normalized):
        raise ValueError("task_names must not contain duplicates")
    return normalized


def _completed_rollout(ctx: OperatorContext) -> RolloutResult | None:
    if ctx.config.get("reuse_completed") is not True:
        return None
    rollout_dir = ctx.run_dir / "rollout"
    try:
        summary = json.loads((rollout_dir / "summary.json").read_text())
        artifacts = json.loads((rollout_dir / "artifacts.json").read_text())
        cases = json.loads((rollout_dir / "cases.json").read_text())
        harbor_state = json.loads((rollout_dir / "harbor-state.json").read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if (
        not isinstance(summary, dict)
        or summary.get("variant") != "harbor"
        or not isinstance(artifacts, list)
        or not all(isinstance(item, str) and item for item in artifacts)
        or "rollout/cases.json" not in artifacts
        or "rollout/harbor-state.json" not in artifacts
        or not isinstance(cases, list)
        or not cases
        or not isinstance(harbor_state, dict)
        or harbor_state.get("schema_version") != 1
        or summary.get("tasks_observed") != len(cases)
    ):
        return None
    return RolloutResult(summary=summary, artifacts=artifacts)
