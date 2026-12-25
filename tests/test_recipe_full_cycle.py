"""Old recipe generations with real operators and local service substitutes.

Run with --run-slow after recipe/operator/driver changes. Linux seccomp blocks
network in the CLI and every descendant; no Docker or model service is used.
"""

import ctypes.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import UV_SOURCE_RECIPES, generated_workspace_uv_env, write_locked_miniswe_seed, write_tb20_dataset

from evolve.config import load_config
from evolve.workspace import InitOptions, init_workspace

FIXTURES = Path(__file__).parent / "fixtures/recipe_cycle"
RECIPES = (
    "aevolve",
    "aevolve_miniswe",
    "ahe",
    "ahe_codex",
    "gepa",
    "gepa_miniswe",
    "hill_climb",
    "hill_climb_codex",
    "hyperagents",
    "hyperagents_codex",
    "meta_harness",
    "meta_harness_codex",
    "darwinx",
    "darwinx_codex",
    "modular_rsi",
    "modular_rsi_codex",
    "rrsi",
    "rrsi_codex",
)


@pytest.mark.slow
@pytest.mark.skipif(sys.platform != "linux" or not ctypes.util.find_library("seccomp"), reason="requires Linux seccomp")
@pytest.mark.parametrize("recipe", RECIPES)
def test_old_recipe_completes_generation_without_models(
    tmp_path: Path, recipe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test-only")
    seed = None
    if recipe in UV_SOURCE_RECIPES:
        seed = write_locked_miniswe_seed(tmp_path / "seed")
        prompt = seed / "src/minisweagent/config/mini.yaml"
        prompt.parent.mkdir(parents=True)
        prompt.write_text(
            "agent:\n"
            "  system_template: You are a helpful agent.\n"
            "  instance_template: '{{task}}'\n"
            "model:\n"
            "  observation_template: '{{ output.output }}'\n"
            "  format_error_template: '{{error}}'\n"
        )
    workspace = tmp_path / "workspace"
    init_workspace(
        InitOptions(
            workspace=workspace,
            recipe=recipe,
            seed=str(seed) if seed else None,
            dataset=str(write_tb20_dataset(tmp_path / "tasks")),
        )
    )
    original_config = load_config(workspace / "evolve.yaml")
    wrapper = tmp_path / "uv-offline"
    real_uv = shutil.which("uv")
    assert real_uv
    wrapper.write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        f"if 'harbor' in sys.argv:\n"
        f"    os.execv({sys.executable!r}, [{sys.executable!r}, {str(FIXTURES / 'harbor.py')!r}, *sys.argv[sys.argv.index('harbor') + 1:]])\n"
        f"os.execv({real_uv!r}, [{real_uv!r}, *sys.argv[1:]])\n"
    )
    wrapper.chmod(0o755)
    env = generated_workspace_uv_env()
    env.update(
        {
            "UV_OFFLINE": "1",
            "EVOLVE_UV_BINARY": str(wrapper),
            "RECIPE_HARBOR_LOG": str(tmp_path / "harbor.jsonl"),
            "OPENAI_BASE_URL": "http://127.0.0.1:9/v1",
            "OPENAI_API_KEY": "offline-test-only",
            "TERM": "dumb",
        }
    )
    env.pop("EVAL_STUB", None)
    env["EVOLVE_UV_CACHE_DIR"] = str(tmp_path / "candidate-cache")
    env["EVOLVE_UV_PYTHON_INSTALL_DIR"] = env["UV_PYTHON_INSTALL_DIR"]
    env.pop("EVOLVE_AGENT_COMMAND", None)
    for key in ("GITHUB_ACTIONS", "FORCE_COLOR", "CODEX_AUTH_JSON_PATH", "CODEX_FORCE_AUTH_JSON"):
        env.pop(key, None)
    command = [sys.executable, str(FIXTURES / "offline.py"), "-m", "evolve"]
    rounds = 3 if recipe.startswith("darwinx") else 2 if recipe.startswith(("meta_harness", "modular_rsi")) else 1
    result = subprocess.run(
        [*command, "run", str(workspace), "--max-generations", str(rounds)],
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
    )
    (tmp_path / "driver.log").write_text(result.stdout + result.stderr)
    assert result.returncode == 0, result.stdout + result.stderr
    rows = [json.loads(line) for line in (workspace / "archive.jsonl").read_text().splitlines()]
    is_rrsi = recipe in {"rrsi", "rrsi_codex"}
    first = "1-0" if is_rrsi else "1"
    child = [row for row in rows if row.get("genid") == first and row.get("purpose") == "candidate"]
    assert child, result.stdout + result.stderr
    assert child[-1]["status"] == "complete"
    if recipe.startswith("darwinx"):
        assert 0 < child[-1]["score"] < 1
    else:
        assert child[-1]["score"] == 1.0
    assert child[-1]["selection_eligible"] is True
    baseline = [row for row in rows if row.get("purpose") == "genesis"]
    assert baseline[-1]["score"] == 0.0
    assert all(row.get("cost_usd", 0) == 0 for row in rows)
    run = workspace / f"runs/gen-{first}"
    assert json.loads((run / "gate.json").read_text())["valid_parent"] is True
    assert json.loads((run / "record/fields.json").read_text())
    best = json.loads((workspace / "best_ever.json").read_text())
    assert best["score"] == 1.0
    if recipe.startswith("darwinx"):
        assert best["genid"] == "3"
    elif not recipe.startswith("modular_rsi"):
        assert best["genid"] == first
    analysis = json.loads((run / "analyze/summary.json").read_text())
    second = workspace / "runs/gen-2"
    if recipe.startswith("meta_harness"):
        history = json.loads((second / "analyze/history.json").read_text())
        assert [v["genid"] for v in history] == ["0", "1"]
        assert [v["avg_pass_rate"] for v in history] == [0, 1]
        assert all(
            (workspace / v["source"]).is_dir() and len(json.loads((workspace / v["traces"]).read_text())) == 100
            for v in history
        )
        assert json.loads((second / "analyze/frontier.json").read_text())["_best"]["genid"] == "1"
        assert json.loads((second / "record/variant.json").read_text())["avg_pass_rate"] == 0
    if recipe.startswith("darwinx"):
        info = json.loads((run / "analyze/evidence.json").read_text())
        assert info["focus"] == "verification" and len(info["cluster"]["tasks"]) == 50
        promotion = json.loads((run / "validate/promotion.json").read_text())
        assert promotion["confirmed"] and 0 < promotion["probe"]["gain"] < 50
        assert (
            len(json.loads((run / "validate/probe/rollout/cases.json").read_text())) == 5 * promotion["probe"]["gain"]
        )
        assert json.loads((run / "record/node.json").read_text())["confirmed"]
        assert len(json.loads((second / "analyze/evidence.json").read_text())["memory"]) == 1
        assert not json.loads((second / "record/node.json").read_text())["confirmed"]
        assert not json.loads((second / "gate.json").read_text())["valid_parent"]
        third = workspace / "runs/gen-3"
        assert json.loads((third / "mutate/inheritance.json").read_text()) == {"donor": "2", "applied": True}
        assert json.loads((third / "gate/darwinx.json").read_text())["metric"]["missing_union"] == []
        assert json.loads((third / "record/node.json").read_text())["confirmed"]
    if recipe.startswith("modular_rsi"):
        assert analysis["groups"] == {"contrast": 50}
        assert json.loads((second / "analyze/summary.json").read_text())["groups"] == {"efficiency": 50}
        for directory in (run, second):
            outcomes = json.loads((directory / "record/modules.json").read_text())
            assert len(outcomes) == 5 and all(v["retained"] for v in outcomes.values())
            assert (directory / "mutate/run-in/response.json").is_file()
            assert len(json.loads((directory / "validate/rollout/cases.json").read_text())) == 150
    if is_rrsi:
        sibling = workspace / "runs/gen-1-1"
        for rel in ("rollout/cases.json", "analyze/digests.json", "analyze/analysis_report.json"):
            assert (run / rel).read_bytes() == (sibling / rel).read_bytes()
        assert not (sibling / "analyze/judge").exists()
        traces = list((run / "analyze/judge").glob("digester-*/task/inputs/trace.txt"))
        assert len(traces) == 36
        assert all("Fixture feedback: verify the requested output." in trace.read_text() for trace in traces)
        # Both tags are created before either Gate is evaluated.
        candidates = [row for row in rows if row.get("genid") in {"1-0", "1-1"}]
        assert [row["genid"] for row in candidates[:2]] == ["1-0", "1-1"]
        assert not any(row.get("score") is not None for row in candidates[:2])
        for directory in (run, sibling):
            gate = json.loads((directory / "gate/rrsi_decision.json").read_text())
            assert gate["incumbent_C"] == gate["candidate_C"] == 1000
            assert gate["beta1"] == 9.5
            assert gate["calibration"]["method"] == "within_task_trial_bootstrap"
            assert gate["calibration"]["delta"] == 0
            assert json.loads((directory / "mutate/directives.json").read_text())["fan_out"] == 2
            assert len(json.loads((directory / "validate/train-comparison.json").read_text())["paired"]) == 50
            prompt = (directory / "mutate/prompt.md").read_text()
            assert "Agent finishes without running a bounded deliverable check." in prompt
            assert "gate_tasks_improved" not in prompt
        predictions = [
            json.loads(line) for line in (workspace / "runs/rrsi/attribution.jsonl").read_text().splitlines()
        ]
        assert len(predictions) == 2
        assert all(entry["hit_rate"] == 1 for entry in predictions)
    if recipe in {"aevolve", "aevolve_miniswe"}:
        assert analysis["cases"] > 0
        scope_check = json.loads((run / "mutate/scope-check.json").read_text())
        assert scope_check["enforced"] is True
        assert scope_check["ok"] is True
    if recipe in {"ahe", "ahe_codex"}:
        assert analysis["debugger_errors"] == 0
        assert json.loads((run / "mutate/change_manifest.json").read_text())["changes"]
    if recipe in {"gepa", "gepa_miniswe"}:
        comparison = json.loads((run / "validate/comparison.json").read_text())
        assert comparison["accepted"] is True
        assert comparison["child_total"] > comparison["parent_total"]
        assert comparison["child_infra_cases"] == []
    assert load_config(workspace / "evolve.yaml") == original_config
    assert (run / "mutate/patch.diff").read_text()
    assert (tmp_path / "harbor.jsonl").read_text()
    verification = subprocess.run(
        [*command, "verify", str(workspace)], env=env, capture_output=True, text=True, timeout=60
    )
    assert verification.returncode == 0, verification.stdout + verification.stderr


@pytest.mark.skipif(sys.platform != "linux" or not ctypes.util.find_library("seccomp"), reason="requires Linux seccomp")
def test_offline_guard_survives_child_exec() -> None:
    probe = """
import errno, socket
for family in (socket.AF_INET, socket.AF_INET6):
    for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
        try:
            socket.socket(family, kind)
        except OSError as error:
            assert error.errno == errno.EPERM
        else:
            raise RuntimeError('descendant can create a network socket')
with socket.socket(socket.AF_UNIX):
    pass
"""
    child = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {probe!r}], check=True)"
    result = subprocess.run(
        [sys.executable, str(FIXTURES / "offline.py"), "-c", child],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
