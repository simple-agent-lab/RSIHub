"""RRSI pre-evaluation validation: Critic verdict check, full-suite leakage precheck, budget/slot enforcement, and liveness."""

from __future__ import annotations

import os
import subprocess
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from statistics import mean
from typing import Any

import yaml

from evolve.config import operator_blocks, operator_runtime_config
from evolve.frozen import sdk
from evolve.frozen.config import Config, array, boolean, string
from evolve.frozen.interfaces import OperatorContext, ValidateOperator, ValidateResult
from evolve.patching import patch_parent_ref
from evolve.splits import load_manifest, selected_task_names
from library._methods_shared.rrsi import precheck, read_json_safe, write_json_atomic
from library._shared.harbor import HarborRollout

_IGNORED_DIRS = frozenset(
    {".git", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".hypothesis"}
)
PROPOSAL_CONTROL_FILE = Path("target/.rrsi-proposal.json")

CONFIG = Config(
    {
        "evaluate_train": boolean(
            default=False,
            description="Smoke-test and measure the candidate on the parent Train batch for attribution.",
        ),
        "enforce_critic": boolean(
            default=True,
            description="Reject candidates whose pre-evaluation Critic verdict after repair rounds remained 'reject'.",
        ),
        "enforce_edit_budget": boolean(
            default=True,
            description="Reject candidates declaring more independent edits than annealed budget b_t.",
        ),
        "enforce_reserved_slot": boolean(
            default=True,
            description="Reject stalled reserved-slot candidates that fail to exercise an untried component in U_t.",
        ),
        "prompt_path": string(
            description="Optional prompt/config file to verify for non-emptiness and YAML/placeholder validity."
        ),
        "required_placeholders": array(
            string(),
            default=[],
            description="Required template placeholders that must remain intact in prompt_path.",
        ),
    }
)


def _python_files(root: Path) -> list[Path]:
    if not root.is_dir() or root.is_symlink():
        return []
    found: list[Path] = []
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(name for name in dirnames if name not in _IGNORED_DIRS)
        cur_path = Path(current)
        for filename in sorted(filenames):
            if not filename.endswith(".py"):
                continue
            path = cur_path / filename
            if path.is_file() and not path.is_symlink():
                found.append(path)
    return found


def _git_diff_against_parent(checkout: Path, parent_ref: str) -> str:
    tracked = subprocess.run(
        ["git", "-C", str(checkout), "diff", parent_ref, "--", "target", "operators"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    untracked = subprocess.run(
        ["git", "-C", str(checkout), "ls-files", "--others", "--exclude-standard", "--", "target", "operators"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    parts = [tracked.rstrip("\n")] if tracked.strip() else []
    for rel in sorted(line.strip() for line in untracked.splitlines() if line.strip()):
        full = checkout / rel
        if not full.is_file() or full.is_symlink():
            continue
        try:
            lines = full.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        parts.append(
            "\n".join(
                [
                    f"diff --git a/{rel} b/{rel}",
                    "--- /dev/null",
                    f"+++ b/{rel}",
                    *[f"+{line}" for line in lines],
                ]
            )
        )
    return ("\n".join(parts) + "\n") if parts else ""


def _split_task_sets(workspace: Path) -> tuple[list[str], list[str]]:
    """Return ``(public_train_ids, private_gate_and_sealed_ids)`` from ``evaluator/splits.json``."""
    splits_path = workspace / "evaluator" / "splits.json"
    if not splits_path.is_file():
        return [], []
    try:
        manifest = load_manifest(splits_path)
        train_ids = list(selected_task_names(manifest, "train"))
        private_ids = list(selected_task_names(manifest, "gate")) + list(selected_task_names(manifest, "sealed"))
        return train_ids, private_ids
    except Exception:
        return [], []


def _train_rewards(cases: list[dict[str, Any]]) -> dict[str, list[float]]:
    rewards: dict[str, list[float]] = defaultdict(list)
    for case in cases:
        reward = case.get("reward")
        if case.get("task_name") and isinstance(reward, (int, float)) and not isinstance(reward, bool):
            rewards[case["task_name"]].append(float(reward))
    return rewards


def _compare_train(checkout: Path, ctx: OperatorContext, train_ids: list[str]) -> dict[str, Any]:
    """Reuse the two liveness trials in the paired comparison. No extra task partition."""
    parent = read_json_safe(ctx.run_dir / "rollout" / "cases.json") or []
    names = sorted({case["task_name"] for case in parent if case.get("task_name")})
    if not names or not set(names).issubset(train_ids):
        return {"accept": False, "reason": "missing or invalid parent Train batch"}
    cfg = operator_runtime_config(operator_blocks(checkout), "rollout")
    attempts = int(cfg.get("n_attempts", 1))
    child = []
    for stage, tasks in (("smoke", names[:2]), ("remaining", names[2:])):
        if not tasks:
            continue
        root = ctx.run_dir / "validate" / stage
        config = {
            **cfg,
            "split": "train",
            "task_names": tasks,
            "budget_tasks": len(tasks),
            "jobs_dir": str(root / "jobs"),
            "reuse_completed": False,
        }
        trial_ctx = replace(ctx, checkout=checkout, run_dir=root, config=config)
        result = HarborRollout().rollout(checkout, trial_ctx)
        write_json_atomic(root / "rollout" / "summary.json", result.summary)
        cases = read_json_safe(root / "rollout" / "cases.json") or []
        if stage == "smoke":
            scores = _train_rewards(cases)
            if any(len(scores[name]) != attempts for name in tasks) or any(
                (case.get("exception") or {}).get("type") for case in cases
            ):
                return {"accept": False, "reason": "Train smoke trials missing or raised exceptions", "smoke": tasks}
        child.extend(cases)
    before, after = _train_rewards(parent), _train_rewards(child)
    paired = {
        name: {"parent": mean(before[name]), "candidate": mean(after[name])}
        for name in names
        if len(before[name]) == len(after[name]) == attempts
    }
    return {
        "accept": bool(paired),
        "reason": "paired Train comparison" if paired else "no comparable Train tasks",
        "smoke": names[:2],
        "paired": paired,
        "unmeasured": sorted(set(names) - paired.keys()),
        "improved": [name for name, scores in paired.items() if scores["candidate"] > scores["parent"]],
        "regressed": [
            name for name, scores in paired.items() if scores["parent"] - scores["candidate"] >= 1 / attempts - 1e-12
        ],
    }


class RrsiValidate(ValidateOperator):
    """Host-side pre-evaluation screen enforcing RRSI liveness, full-suite anti-leakage, and proposal constraints."""

    def validate(self, checkout: Path, ctx: OperatorContext) -> ValidateResult:
        val_dir = ctx.run_dir / "validate"
        val_dir.mkdir(parents=True, exist_ok=True)
        checks: dict[str, Any] = {}

        if (checkout / PROPOSAL_CONTROL_FILE).exists() or (checkout / PROPOSAL_CONTROL_FILE).is_symlink():
            write_json_atomic(val_dir / "rrsi_validate.json", {"accept": False, "reason": "unstripped proposal file"})
            return ValidateResult(
                False,
                "control file target/.rrsi-proposal.json must not remain in candidate tree",
                ["validate/rrsi_validate.json"],
            )

        # 1. Python compile liveness across target/ (and operators/ if present)
        py_files = _python_files(checkout / "target")
        compiled: list[str] = []
        for path in py_files:
            rel = path.relative_to(checkout).as_posix()
            try:
                compile(path.read_bytes(), str(path), "exec")
                compiled.append(rel)
            except (OSError, SyntaxError) as exc:
                checks["compile_error"] = {"file": rel, "error": str(exc)}
                write_json_atomic(val_dir / "rrsi_validate.json", {"accept": False, **checks})
                return ValidateResult(False, f"python compile failed for {rel}: {exc}", ["validate/rrsi_validate.json"])
        checks["compiled_python_files"] = len(compiled)

        # 2. Prompt / YAML config & placeholder integrity
        prompt_rel = str(ctx.config.get("prompt_path") or "").strip()
        if not prompt_rel:
            if (checkout / "target/src/minisweagent/config/mini.yaml").is_file():
                prompt_rel = "target/src/minisweagent/config/mini.yaml"
            elif (checkout / "target/prompt.md").is_file():
                prompt_rel = "target/prompt.md"

        placeholders = [str(p) for p in (ctx.config.get("required_placeholders") or []) if str(p)]
        if prompt_rel:
            prompt_file = checkout / prompt_rel
            if not prompt_file.is_file():
                write_json_atomic(
                    val_dir / "rrsi_validate.json",
                    {"accept": False, "missing_prompt": prompt_rel},
                )
                return ValidateResult(
                    False,
                    f"configured prompt_path is missing: {prompt_rel}",
                    ["validate/rrsi_validate.json"],
                )
            text = prompt_file.read_text(encoding="utf-8", errors="replace")
            if not text.strip():
                write_json_atomic(val_dir / "rrsi_validate.json", {"accept": False, "empty_prompt": prompt_rel})
                return ValidateResult(False, f"prompt_path is empty: {prompt_rel}", ["validate/rrsi_validate.json"])
            if prompt_file.suffix in {".yaml", ".yml"}:
                try:
                    parsed_yaml = yaml.safe_load(text)
                except yaml.YAMLError as exc:
                    write_json_atomic(
                        val_dir / "rrsi_validate.json",
                        {"accept": False, "yaml_error": str(exc)},
                    )
                    return ValidateResult(
                        False,
                        f"invalid YAML in {prompt_rel}: {exc}",
                        ["validate/rrsi_validate.json"],
                    )
                if not isinstance(parsed_yaml, dict):
                    write_json_atomic(val_dir / "rrsi_validate.json", {"accept": False, "yaml_root": prompt_rel})
                    return ValidateResult(
                        False,
                        f"YAML root in {prompt_rel} must be a mapping",
                        ["validate/rrsi_validate.json"],
                    )
            for token in placeholders:
                if token not in text:
                    write_json_atomic(
                        val_dir / "rrsi_validate.json",
                        {"accept": False, "missing_placeholder": token, "prompt_path": prompt_rel},
                    )
                    return ValidateResult(
                        False,
                        f"missing required placeholder {token!r} in {prompt_rel}",
                        ["validate/rrsi_validate.json"],
                    )

        # 3. Pre-evaluation Critic verdict check
        critic = read_json_safe(ctx.run_dir / "mutate" / "critic.json")
        if bool(ctx.config.get("enforce_critic", True)):
            if not isinstance(critic, dict) or critic.get("verdict") != "accept":
                failures = critic.get("reasons") if isinstance(critic, dict) else None
                reasons = "; ".join(str(r) for r in (failures or ["missing or invalid Critic acceptance"]))
                checks["critic"] = critic
                write_json_atomic(val_dir / "rrsi_validate.json", {"accept": False, **checks})
                return ValidateResult(
                    False,
                    f"RRSI Critic rejected candidate: {reasons[:360]}",
                    ["validate/rrsi_validate.json"],
                )

        # 4. Trusted host-side deterministic precheck against ALL splits (Train + redacted Gate/Sealed)
        parent_ref = patch_parent_ref(checkout, ctx)
        diff = _git_diff_against_parent(checkout, parent_ref)
        train_ids, private_ids = _split_task_sets(ctx.workspace)
        precheck_hits = precheck(diff, public_task_ids=train_ids, private_task_ids=private_ids)
        if precheck_hits:
            checks["precheck_hits"] = precheck_hits
            write_json_atomic(val_dir / "rrsi_validate.json", {"accept": False, **checks})
            return ValidateResult(
                False,
                "RRSI leakage/verifier precheck failed: " + "; ".join(precheck_hits),
                ["validate/rrsi_validate.json"],
            )

        # 5. Edit budget b_t and reserved exploration slot enforcement
        directives = read_json_safe(ctx.run_dir / "mutate" / "directives.json")
        proposal = read_json_safe(ctx.run_dir / "mutate" / "proposal.json")
        if ctx.config.get("enforce_edit_budget", True) or ctx.config.get("enforce_reserved_slot", True):
            if not isinstance(directives, dict) or not isinstance(proposal, dict) or not proposal.get("edits"):
                reason = "missing RRSI directives or edit declaration"
                write_json_atomic(val_dir / "rrsi_validate.json", {"accept": False, "reason": reason})
                return ValidateResult(False, reason, ["validate/rrsi_validate.json"])
            edits = proposal.get("edits") if isinstance(proposal.get("edits"), list) else []
            budget = int(directives.get("b_t", 4))
            if bool(ctx.config.get("enforce_edit_budget", True)) and not 1 <= len(edits) <= budget:
                checks["budget_violation"] = {"n_edits": len(edits), "b_t": budget}
                write_json_atomic(val_dir / "rrsi_validate.json", {"accept": False, **checks})
                return ValidateResult(
                    False,
                    f"candidate bundled {len(edits)} edits exceeding annealed edit budget b_t={budget}",
                    ["validate/rrsi_validate.json"],
                )
            explore = directives.get("explore") if isinstance(directives.get("explore"), dict) else {}
            if bool(ctx.config.get("enforce_reserved_slot", True)) and explore.get("reserved_slot"):
                untried = {str(x) for x in (explore.get("untried") or [])}
                touched = {str(e.get("component")) for e in edits if isinstance(e, dict)}
                if untried and not (touched & untried):
                    checks["reserved_slot_violation"] = {"untried": sorted(untried), "touched": sorted(touched)}
                    write_json_atomic(val_dir / "rrsi_validate.json", {"accept": False, **checks})
                    return ValidateResult(
                        False,
                        f"reserved exploration slot requires an untried component in {sorted(untried)}, got {sorted(touched)}",
                        ["validate/rrsi_validate.json"],
                    )

        artifacts = ["validate/rrsi_validate.json"]
        if ctx.config.get("evaluate_train"):
            comparison = _compare_train(checkout, ctx, train_ids)
            write_json_atomic(val_dir / "train-comparison.json", comparison)
            artifacts.append("validate/train-comparison.json")
            checks["paired_train_tasks"] = len(comparison.get("paired", {}))
            if not comparison["accept"]:
                write_json_atomic(
                    val_dir / "rrsi_validate.json", {"accept": False, "reason": comparison["reason"], **checks}
                )
                return ValidateResult(False, comparison["reason"], artifacts)
        checks["accept"] = True
        write_json_atomic(val_dir / "rrsi_validate.json", checks)
        return ValidateResult(
            True,
            "RRSI compile, placeholder, leakage precheck, and budget/exploration checks passed",
            artifacts,
        )


if __name__ == "__main__":
    sdk.main(RrsiValidate, config_schema=CONFIG)
