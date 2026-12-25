"""Deterministic Harbor transport for real recipe operators, never a model client."""

import json
import os
import shutil
import sys
from pathlib import Path

MARKER = "Offline recipe regression mutation"


def option(*names, default=None):
    for name in names:
        if name in sys.argv:
            return sys.argv[sys.argv.index(name) + 1]
    if default is not None:
        return default
    raise ValueError(f"missing option {names}")


def write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


def trial(root, name, reward, message, attempt=0):
    directory = root / (name + "__offline" + (f"-{attempt}" if attempt else ""))
    write(
        directory / "result.json",
        {
            "trial_name": directory.name,
            "task_name": name,
            "agent_info": {"name": "codex", "version": "offline", "model_info": {"name": "offline", "provider": None}},
            "exception_info": None,
            "agent_result": {"n_input_tokens": 800, "n_cache_tokens": 0, "n_output_tokens": 200, "cost_usd": 0},
            "verifier_result": {"rewards": {"reward": reward}},
        },
    )
    write(directory / "agent/trajectory.json", {"steps": [{"source": "agent", "message": message}]})
    return directory


def main():
    with Path(os.environ["RECIPE_HARBOR_LOG"]).open("a") as log:
        log.write(json.dumps(sys.argv[1:]) + "\n")
    root = Path(option("--jobs-dir")) / option("--job-name", default="offline-job")
    if sys.argv[1] == "exec":
        source = Path(option("--path", "-p"))
        directory = trial(root, "task-0001", 1, "Completed deterministic mutation.")
        if (source / "workspace").exists():
            artifact = directory / "artifacts/app/task/workspace"
            shutil.copytree(source / "workspace", artifact)
            prompt = artifact / "target/prompt.md"
            if not prompt.exists():
                prompt = artifact / "target/knowledge.md"
            if not prompt.exists():
                prompt = artifact / "target/src/minisweagent/config/mini.yaml"
            config = (artifact / "evolve.yaml").read_text() if (artifact / "evolve.yaml").exists() else ""
            if (artifact / "training-evidence.json").exists() and not config:
                evidence = json.loads((artifact / "training-evidence.json").read_text())
                module = evidence["module"]
                assert not (artifact / "runs").exists()
                prior = list((artifact / "target/modular_rsi").glob("*.json"))
                assert len(prior) == (5 if evidence["history"] else 0)
                write(
                    artifact / evidence["scope"]["policy_file"],
                    {"functions": [{"name": module, "when": "applicable", "behavior": MARKER + str(len(prior))}]},
                )
            elif prompt.name == "mini.yaml" and "operator: gepa\n" in config:
                import re

                import yaml

                data = yaml.safe_load(prompt.read_text())
                task_text = (source / "instruction.md").read_text() if (source / "instruction.md").is_file() else ""
                match = re.search(r"`(agent|model)\.([a-z_]+)`", task_text)
                section, field = (match.group(1), match.group(2)) if match else ("agent", "system_template")
                data[section][field] = str(data[section][field]) + f"\n# {MARKER}"
                prompt.write_text(yaml.safe_dump(data, sort_keys=False))
            else:
                prompt.write_text(prompt.read_text() + f"\n# {MARKER}\n")
            if "operator: meta_harness\n" in config and (artifact / "runs/gen-2").exists():
                previous = json.loads((artifact / "runs/gen-2/analyze/history.json").read_text())[-1]
                assert (artifact / previous["traces"]).is_file()
                assert (artifact / previous["source"]).is_dir()
                assert MARKER in (artifact / previous["source"] / prompt.relative_to(artifact / "target")).read_text()
            if "operator: ahe\n" in config:
                write(
                    artifact / "target/.ahe-change-manifest.json",
                    {
                        "iteration": "1",
                        "changes": [
                            {
                                "id": "chg-1",
                                "type": "improvement",
                                "description": MARKER,
                                "files": [str(prompt.relative_to(artifact))],
                                "failure_pattern": "offline fixture",
                                "predicted_fixes": [],
                                "risk_tasks": [],
                                "constraint_level": "prompt",
                                "why_this_component": "exercise prompt mutation",
                            }
                        ],
                    },
                )
            if "operator: rrsi\n" in config:
                write(
                    artifact / "target/.rrsi-proposal.json",
                    {
                        "summary": MARKER,
                        "edits": [
                            {
                                "id": "C1",
                                "component": "prompt",
                                "hypothesis": MARKER,
                                "targets_mode": "premature_completion_without_verification",
                                "predicted_affected": [
                                    json.loads(next((artifact / "runs").glob("gen-*/rollout/cases.json")).read_text())[
                                        0
                                    ]["task_name"]
                                ],
                                "retroactive_check": "Look for a verification step before completion.",
                            }
                        ],
                    },
                )
            exported = "/app/task/workspace"
        else:
            exported = "/logs/artifacts"
            if root.name.startswith("modular-"):
                evidence = json.loads((source / "inputs/evidence.json").read_text())
                if root.name.startswith("modular-analyze-"):
                    findings = []
                    for task, group in evidence["tasks"].items():
                        for module in evidence["modules"]:
                            findings.append(
                                {
                                    "task": task,
                                    "module": module,
                                    "function": module,
                                    "trials": list(group["trials"]),
                                    "mechanism": "fixture",
                                    "evidence": "verified trial group",
                                    "change": "fixture",
                                }
                            )
                    result = {"findings": findings}
                elif root.name.startswith("modular-cluster-"):
                    groups = {}
                    for i, f in enumerate(evidence["findings"]):
                        groups.setdefault(f["module"], []).append(i)
                    result = {"clusters": list(groups.values())}
                elif root.name.startswith("modular-integrate-"):
                    result = {"retire": [], "refine": {}, "reason": "independent fixture policies"}
                else:
                    result = {"accept": True, "reason": "valid diff"}
                response = json.dumps(result)
                resp_name = "modular.json"
            elif root.name.startswith("darwinx-capabilities-"):
                evidence = json.loads((source / "inputs/evidence.json").read_text())
                response = json.dumps(
                    {
                        "groups": [
                            {
                                "capability": "verification",
                                "evidence": "fixture divergence",
                                "hypothesis": "validate final state",
                                "tasks": list(range(len(evidence["names"]))),
                            }
                        ]
                    }
                )
                resp_name = "darwinx-capabilities.json"
            elif root.name.startswith(("darwinx-promote-", "darwinx-probe-")):
                response = json.dumps({"verdict": "promote", "reason": "Paired fixture gains with no losses"})
                resp_name = "darwinx.json"
            elif root.name.startswith("trajectory-judge-"):
                response = json.dumps(
                    {"score": 2, "category": "missing_output", "outcome": "failed", "failure_reason": "fixture"}
                )
                resp_name = "ahe-debugger-response.md"
            elif root.name.startswith("rrsi-digester-"):
                response = json.dumps(
                    {
                        "task_id": "offline-task",
                        "lens": "failure",
                        "blocker": "missing verification before submission",
                        "narrative": "Deterministic offline digester fixture.",
                        "evidence": [{"where": "step 1", "quote": "fixture"}],
                        "verifier_evidence": "assertion failed",
                        "needed_instead": "verify output before completing",
                    }
                )
                resp_name = "rrsi-digest.json"
            elif root.name.startswith("rrsi-analyst-"):
                response = json.dumps(
                    {
                        "failure_modes": [
                            {
                                "mode": "premature_completion_without_verification",
                                "n_tasks": 1,
                                "affected_tasks": ["offline-task"],
                                "description": "Agent finishes without running a bounded deliverable check.",
                                "needed_instead": "Run one bounded verification pass before submitting.",
                                "representative_evidence": [
                                    {"task_id": "offline-task", "where": "step 1", "quote": "fixture"}
                                ],
                            }
                        ],
                        "capability_gaps": [],
                        "success_habits": [],
                    }
                )
                resp_name = "rrsi-analysis-report.json"
            elif root.name.startswith("rrsi-critic-"):
                response = json.dumps({"verdict": "accept", "reasons": [], "risk_notes": []})
                resp_name = "rrsi-critic-verdict.json"
            else:
                response = "ROOT CAUSE: deterministic fixture; inspect candidate instructions."
                resp_name = "ahe-debugger-response.md"
            report = directory / "artifacts/logs/artifacts" / resp_name
            report.parent.mkdir(parents=True)
            report.write_text(response + "\n")
            write(directory / "agent/trajectory.json", {"steps": [{"source": "agent", "message": response}]})
        write(
            directory / "artifacts/manifest.json",
            [
                {
                    "source": exported,
                    "destination": "artifacts" + exported,
                    "type": "directory",
                    "status": "ok",
                    "service": None,
                }
            ],
        )
        count = 1
    elif sys.argv[1] == "run":
        names = [sys.argv[i + 1] for i, value in enumerate(sys.argv) if value == "--include-task-name"]
        assert names, "rollout must specify its actual task selection"
        candidates = [value.split("=", 1)[1] for value in sys.argv if value.startswith("EVOLVE_CANDIDATE_SOURCE=")]
        assert candidates
        candidate = Path(candidates[0])
        reward = int(
            any(
                MARKER in path.read_text()
                for path in candidate.rglob("*")
                if path.is_file() and path.suffix in {".md", ".yaml"}
            )
        )
        attempts = int(option("--n-attempts", default="1"))
        config = candidate.parent / "evolve.yaml"
        method = config.read_text() if config.exists() else ""
        if "operator: meta_harness" in method:
            if any(
                path.read_text().count(MARKER) > 1
                for path in candidate.rglob("*")
                if path.is_file() and path.suffix in {".md", ".yaml"}
            ):
                reward = 0
        markers = max(
            (
                path.read_text().count(MARKER)
                for path in candidate.rglob("*")
                if path.is_file() and path.suffix in {".md", ".yaml"}
            ),
            default=0,
        )
        for name in names:
            if "operator: darwinx" in method:
                # The rejected second branch solves the other half. Recombination inherits both.
                reward = int(markers >= 3 or (markers > 0 and sum(name.encode()) % 2 == markers - 1))
            for attempt in range(attempts):
                mixed = "operator: modular_rsi" in method and attempts == 3 and attempt == 0
                trial(root, name, 1 if mixed else reward, "Fixture feedback: verify the requested output.", attempt)
        count = len(names) * attempts
    else:
        raise ValueError("only Harbor exec and run are allowed")
    write(root / "result.json", {"stats": {"n_completed_trials": count}})


if __name__ == "__main__":
    main()
