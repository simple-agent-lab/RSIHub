import json
from pathlib import Path

from evolve.integrations.harbor._agent_roles import (
    CANDIDATE_MINISWE_AGENT,
    INSTALLED_MINISWE_AGENT,
    LEGACY_CANDIDATE_MINISWE_AGENT,
    LEGACY_INSTALLED_MINISWE_AGENT,
    effective_harbor_agent,
    is_candidate_miniswe_agent,
    is_installed_miniswe_agent,
    is_miniswe_meta_agent,
    uses_miniswe_meta_submission,
    uses_miniswe_submission,
)
from evolve.mutate_budget import uses_harbor_per_attempt_timeout
from library._shared.runners.harbor import _installed_miniswe_config_command
from library.analyze.ahe import TaskAnalysisJob, _debugger_runner_config, _debugger_runner_prompt


def test_miniswe_role_predicates_accept_only_exact_first_party_identifiers() -> None:
    assert is_installed_miniswe_agent(INSTALLED_MINISWE_AGENT)
    assert is_installed_miniswe_agent(LEGACY_INSTALLED_MINISWE_AGENT)
    assert is_candidate_miniswe_agent(CANDIDATE_MINISWE_AGENT)
    assert is_candidate_miniswe_agent(LEGACY_CANDIDATE_MINISWE_AGENT)

    assert not is_installed_miniswe_agent("custom:InstalledMiniSweAgent")
    assert not is_installed_miniswe_agent("custom:FileTaskMiniSweAgent")
    assert not is_candidate_miniswe_agent("custom:CandidateMiniSweAgent")
    assert not is_candidate_miniswe_agent("custom:MiniSweSourceAgent")


def test_submission_contract_is_limited_to_installed_miniswe_agents() -> None:
    assert uses_miniswe_submission("mini-swe-agent")
    assert uses_miniswe_submission(INSTALLED_MINISWE_AGENT)
    assert uses_miniswe_submission(LEGACY_INSTALLED_MINISWE_AGENT)
    assert not uses_miniswe_submission(CANDIDATE_MINISWE_AGENT)
    assert not uses_miniswe_submission("custom:FileTaskMiniSweAgent")


def test_use_evolved_agent_switches_meta_roles_to_candidate_miniswe(tmp_path: Path) -> None:
    base_cfg = {
        "runner": "harbor",
        "agent": INSTALLED_MINISWE_AGENT,
        "model": "openai/gpt-5.4",
        "image": "evolve-mutate-app:20260724-tools-mswe245",
        "agent_kwargs": {"version": "2.4.5", "reasoning_effort": "high", "cost_limit": 0},
    }
    evolved_cfg = {**base_cfg, "use_evolved_agent": True}
    assert effective_harbor_agent(base_cfg) == INSTALLED_MINISWE_AGENT
    assert effective_harbor_agent(evolved_cfg) == CANDIDATE_MINISWE_AGENT
    assert is_miniswe_meta_agent(CANDIDATE_MINISWE_AGENT)
    assert uses_miniswe_meta_submission(evolved_cfg)
    assert uses_harbor_per_attempt_timeout(evolved_cfg)

    checkout = tmp_path / "checkout"
    workspace = tmp_path / "workspace"
    (checkout / "target").mkdir(parents=True)
    (checkout / "target" / "prompt.txt").write_text("v1")
    (checkout / "evolve.yaml").write_text(
        "evaluator:\n  candidate_runtime:\n    variant: uv\n    project: target\n    python: '3.12'\n"
    )
    (workspace / "runs" / "runtime" / "uv-cache").mkdir(parents=True)
    (workspace / "runs" / "runtime" / "uv-cache" / "marker").write_text("ok")
    (workspace / "runs" / "runtime" / "uv-python").mkdir(parents=True)
    (workspace / "runs" / "runtime" / "uv-python" / "marker").write_text("ok")

    source = tmp_path / "task"
    source.mkdir()
    prompt_path = tmp_path / "run" / "prompt.md"
    prompt_path.parent.mkdir()
    prompt_path.write_text("test instruction")
    cmd = _installed_miniswe_config_command(
        ["harbor"],
        source,
        prompt_path,
        tmp_path / "jobs",
        tmp_path / "tasks",
        "job-1",
        evolved_cfg,
        artifact="/app/task/workspace",
        agent_timeout_s=600.0,
        checkout=checkout,
        workspace=workspace,
    )
    assert cmd[:3] == ["harbor", "exec", "--config"]
    exec_cfg = json.loads(Path(cmd[3]).read_text())
    agent_block = exec_cfg["map"]["job"]["agents"][0]
    assert agent_block["name"] == CANDIDATE_MINISWE_AGENT
    assert "version" not in agent_block.get("kwargs", {})
    assert agent_block["env"]["EVOLVE_CANDIDATE_SOURCE"] == str((checkout / "target").resolve())
    assert agent_block["env"]["MINISWE_REASONING_EFFORT"] == "high"
    assert agent_block["env"]["UV_OFFLINE"] == "1"
    mounts = exec_cfg["map"]["job"]["environment"]["mounts"]
    assert any(m["target"] == "/opt/evolve/uv/cache" and "read_only" not in m for m in mounts)
    assert "verifier" not in exec_cfg["map"]["job"]

    ro_cmd = _installed_miniswe_config_command(
        ["harbor"],
        source,
        prompt_path,
        tmp_path / "ro-jobs",
        tmp_path / "ro-tasks",
        "job-ro",
        evolved_cfg,
        artifact=None,
        agent_timeout_s=300.0,
        checkout=checkout,
        workspace=workspace,
    )
    ro_exec_cfg = json.loads(Path(ro_cmd[3]).read_text())
    assert ro_exec_cfg["map"]["job"]["verifier"] == {"disable": True}

    checkout_ahe = tmp_path / "ahe-checkout"
    checkout_ahe.mkdir()
    (checkout_ahe / "evolve.yaml").write_text(
        "operators:\n"
        "  mutate:\n"
        "    operator: ahe\n"
        "    config:\n"
        "      runner: harbor\n"
        "      agent: codex\n"
        "      model: openai/gpt-5.4\n"
        "      use_evolved_agent: true\n"
    )
    dbg_cfg = _debugger_runner_config(checkout_ahe, {})
    assert dbg_cfg["use_evolved_agent"] is True
    job = TaskAnalysisJob(
        task_name="demo",
        cases=({"task_name": "demo", "outcome": "failed"},),
        n_pass=0,
        n_fail=1,
        n_timeout=0,
        mode="failure",
    )
    assert "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT" in _debugger_runner_prompt(job, dbg_cfg)
