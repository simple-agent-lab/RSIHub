"""Behavioral invariants of the three harness search profiles, without model calls."""

import random
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from library._methods_shared.darwinx import choose, compare, protected_baseline, signals, theme
from library._methods_shared.harness_search.edit import review_checkout
from library._methods_shared.harness_search.trials import execution_failed, paired_gate, rates, read, save, train_cases
from library._methods_shared.meta_harness import entry, frontier, history, publish
from library._methods_shared.modular_rsi import group_cases, rank, supported, trajectory_memory
from library._methods_shared.modular_rsi.scope import AGENT, CODEX, MINI, compose, extract, library_path, refine
from library.gate.darwinx import DarwinXGate
from library.record.darwinx import DarwinXRecord
from library.select.meta_harness import MetaHarnessSelect


def trial(name, value, i=0):
    return {
        "task_name": name,
        "reward": value,
        "outcome": "passed" if value == 1 else "failed",
        "trial_name": f"{name}-{i}",
    }


def test_incomplete_trials_do_not_become_failures():
    cases = [trial("one", 0), trial("one", 1, 1)]
    assert rates(cases, ["one"], 2) == {"one": 0.5}
    assert rates(cases, ["one", "two"], 2) is None
    assert rates(cases, ["two"], 2) is None
    assert rates([cases[0]] * 2, ["one"], 2) is None
    assert rates([trial("one", None)], ["one"], 1) is None
    assert rates([{**cases[0], "outcome": "infra_error"}], ["one"], 1) is None


def test_only_agent_deadlines_count_as_failures(tmp_path):
    save(tmp_path / "evolve.yaml", {"evaluator": {"benchmark_timeout_is_zero": True}})
    timeout = {**trial("t", None), "outcome": "agent_error", "exception": {"type": "AgentTimeoutError"}}
    infra = {**trial("u", None), "outcome": "infra_error", "exception": {"type": "EnvironmentTimeoutError"}}
    save(tmp_path / "trials.json", [timeout, infra])
    scored, unresolved = train_cases(tmp_path, tmp_path / "trials.json")
    assert rates([scored], ["t"], 1) == {"t": 0} and not execution_failed([scored])
    assert rates([unresolved], ["u"], 1) is None and execution_failed([unresolved])
    assert timeout["reward"] is None


def evaluation(values):
    return {
        "selection_eligible": True,
        "outcome": "benchmark_complete",
        "task_set_hash": "gate",
        "expected_trials": len(values) * 2,
        "task_vector": {
            "tasks": {
                k: {"trials": [{"trial": i, "status": "benchmark_complete", "reward": v} for i in range(2)]}
                for k, v in values.items()
            }
        },
    }


def test_gate_requires_complete_matching_trials_and_membership():
    base = evaluation({"a": 1, "b": 0})
    assert paired_gate(base, base) == ({"a": 1, "b": 0}, {"a": 1, "b": 0})
    assert not paired_gate(base, evaluation({"a": 1, "c": 1}))
    assert not paired_gate(base, {**base, "task_set_hash": "other"})
    incomplete = evaluation({"a": 1, "b": 0})
    incomplete["task_vector"]["tasks"]["b"]["trials"].pop()
    assert not paired_gate(base, incomplete)
    bad = evaluation({"a": 1, "b": 0})
    bad["task_vector"]["tasks"]["a"]["trials"][0]["status"] = "infra_error"
    assert not paired_gate(base, bad)


def test_frontier_keeps_losing_specialist_and_selects_train_champion(tmp_path):
    for genid, values in [("1", {"a": 1, "b": 1, "c": 0}), ("2", {"a": 0, "b": 0, "c": 1})]:
        save(tmp_path / f"runs/gen-{genid}/record/variant.json", entry(genid, "0", values, tmp_path / genid, []))
    leaders = frontier(history(tmp_path))
    assert leaders["_best"]["genid"] == "1" and leaders["c"]["genid"] == "2"
    archive = SimpleNamespace(valid_parents=lambda: [{"genid": "1", "score": 0.2}, {"genid": "2", "score": 1}])
    assert MetaHarnessSelect().pick(archive, SimpleNamespace(workspace=tmp_path)).parents == ["1"]


def test_darwinx_positive_net_gain_can_lose_protection(tmp_path):
    before, after = {"a": 1, "b": 0, "c": 0}, {"a": 0, "b": 1, "c": 1}
    result = compare(before, after, 0)
    assert result["gain"] == 1 and result["regression"] == 1 and result["kind"] == "tradeoff"
    assert not result["eligible"]
    assert compare(before, after, 1)["eligible"]
    ctx = SimpleNamespace(run_dir=tmp_path, config={"regression_budget": 0})
    save(tmp_path / "validate/promotion.json", {"confirmed": True})
    save(tmp_path / "select/darwinx.json", {"donor": None})
    gate = DarwinXGate()
    assert gate.decide(evaluation(after), evaluation(before), ctx).decision == "reject"
    assert gate.decide(evaluation({**after, "a": 1}), evaluation(before), ctx).decision == "accept"
    save(tmp_path / "validate/promotion.json", {"confirmed": False})
    assert gate.decide(evaluation({**after, "a": 1}), evaluation(before), ctx).decision == "reject"


def test_darwinx_archived_donor_and_union_veto():
    nodes = [
        {
            "genid": "0",
            "parent": None,
            "rates": {"a": 0, "b": 0, "c": 0},
            "lineage_gain": 0,
            "confirmed": True,
            "measured": True,
        },
        {
            "genid": "1",
            "parent": "0",
            "rates": {"a": 1, "b": 0, "c": 0},
            "lineage_gain": 1,
            "confirmed": True,
            "measured": True,
        },
        {
            "genid": "2",
            "parent": "0",
            "rates": {"a": 0, "b": 1, "c": 0},
            "lineage_gain": 5,
            "confirmed": False,
            "measured": True,
        },
    ]
    plan = choose(nodes, {"0", "1"}, random.Random(7), 0.0, True)
    assert plan["parent"] == "1" and plan["donor"] == "2"
    assert choose(nodes, {"0", "1"}, random.Random(7), 0.0, False)["donor"] is None
    assert not compare(nodes[1]["rates"], {"a": 1, "b": 0, "c": 1}, 0, plan["donor_rates"])["eligible"]
    assert compare(nodes[1]["rates"], {"a": 1, "b": 1, "c": 0}, 0, plan["donor_rates"])["eligible"]


def test_signal_routing_and_failed_teacher():
    rows = [trial("x", 0), trial("y", 0), trial("y", 1, 1), trial("z", 1), trial("w", 0)]
    routed, _ = signals(
        rows,
        {"x": 0, "y": 0.5, "z": 1, "w": 0},
        {"x": {"reward": 1, "trajectory_events": ["reference"]}, "w": {"reward": 0, "trajectory_events": ["bad"]}},
    )
    assert [r["source"] for r in routed.values()] == ["teacher", "self_contrast", "preserve", "failure"]
    assert routed["y"]["pass_indices"] == [2]
    assert "reference" not in routed["w"]


def test_modular_trajectory_memory_never_crosses_tasks_or_splits(tmp_path):
    save(tmp_path / "runs/gen-1/rollout/cases.json", [trial("a", 1)])
    save(tmp_path / "runs/gen-1/gate/cases.json", [trial("b", 1)])
    save(tmp_path / "runs/gen-2/rollout/cases.json", [trial("b", 1)])
    mem = trajectory_memory(SimpleNamespace(workspace=tmp_path, genid="2"))
    groups = group_cases([trial("a", 0), trial("b", 0), trial("c", 1), trial("d", 1), trial("d", 0, 1)], mem)
    assert [g["mode"] for g in groups.values()] == ["historical_contrast", "failure", "efficiency", "contrast"]
    f = {
        "task": "a",
        "module": "tools",
        "function": "call",
        "trials": ["0", "history"],
        "change": "check",
        "evidence": "step 2",
        "mechanism": "argument",
    }
    assert supported(f, groups)
    assert not supported({**f, "task": "b"}, groups)
    assert not supported({**f, "trials": ["0"]}, groups)
    assert not supported({**f, "task": "d", "trials": ["0", "7"]}, groups)


def test_modular_voting_counts_distinct_tasks_only():
    f = {"task": "a", "module": "tools", "function": "call"}
    findings = [f, f, {**f, "task": "b"}, {**f, "function": "other"}]
    assert [x["votes"] for x in rank(findings, [[3], [0, 1, 2]])["tools"]] == [2, 1]
    for groups in ([[0, 3], [1, 2]], [[0, 1], [1, 2, 3]], [[0, 1, 2]]):
        with pytest.raises(ValueError):
            rank(findings, groups)


def policy_update(name):
    return {
        "module": name,
        "methods": {},
        "policy": {"functions": [{"name": name, "when": "relevant", "behavior": "test"}]},
    }


@pytest.mark.parametrize("prompt", [CODEX, MINI])
def test_module_composition_preserves_original_template_and_replaces_old_version(tmp_path, prompt):
    file = tmp_path / prompt
    file.parent.mkdir(parents=True)
    file.write_text(
        "{{ instruction }}" if prompt == CODEX else "agent:\n  system_template: seed\n  instance_template: '{{task}}'\n"
    )
    changes = [policy_update("tools"), policy_update("verification")]
    compose(tmp_path, changes)
    compose(tmp_path, changes)
    text = file.read_text()
    assert text.count("<modular-rsi>") == 1 and text.count("tools.tools") == 1 and "verification.verification" in text
    if prompt == MINI:
        cfg = yaml.safe_load(text)
        assert cfg["agent"]["instance_template"] == "{{task}}" and cfg["agent"]["system_template"].endswith("seed")
    else:
        assert text.endswith("{{ instruction }}")
    assert refine(changes, {"retire": ["tools"]}) == [changes[1]]
    with pytest.raises(ValueError):
        refine(changes, {"refine": {"tools": policy_update("agent_loop")["policy"]}})


def test_reject_unowned_files_and_method_edits(tmp_path):
    base = tmp_path / "parent"
    branch = tmp_path / "branch"
    original = (
        "class DefaultAgent:\n    def run(self):\n        return 0\n    def execute_actions(self):\n        return 1\n"
    )
    for root in (base, branch):
        (root / AGENT).parent.mkdir(parents=True)
        (root / AGENT).write_text(original)
    (branch / AGENT).write_text(original.replace("return 1", "return 2"))
    with pytest.raises(ValueError):
        extract(base, branch, "agent_loop", [str(AGENT)])
    with pytest.raises(ValueError):
        extract(base, branch, "tools", [str(library_path("tools")), "target/extra.py"])
    tools = extract(base, branch, "tools", [str(AGENT)])
    (branch / AGENT).write_text(original.replace("return 0", "return 3"))
    loop = extract(base, branch, "agent_loop", [str(AGENT)])
    compose(base, [tools, loop])
    assert (base / AGENT).read_text() == original.replace("return 1", "return 2").replace("return 0", "return 3")


def test_train_exceptions_override_numeric_scores_and_do_not_enter_memory(tmp_path):
    case = {**trial("a", 1), "exception": {"type": "RuntimeError"}}
    assert rates([case], ["a"], 1) is None
    save(tmp_path / "runs/gen-1/rollout/cases.json", [case])
    assert not trajectory_memory(SimpleNamespace(workspace=tmp_path, genid="2"))
    anonymous = {**trial("a", 1), "trial_name": None}
    assert rates([anonymous, anonymous], ["a"], 2) is None


def test_tool_error_theme_uses_miniswe_observations():
    case = {"tool_calls": [{}], "observations": ['{"returncode":0,"output":"exit_code:1"}', "plain text"]}
    assert theme(case) == "wrong-output"
    assert theme({**case, "observations": ['{"returncode":2,"output":""}']}) == "tool-error"
    assert theme({**case, "trajectory_events": [{"observations": [{"exit_code": 1}]}]}) == "tool-error"


def test_darwinx_selection_accounts_for_probe_and_noisy_rerun(tmp_path):
    run = tmp_path / "runs/gen-1"
    ctx = SimpleNamespace(run_dir=run, workspace=tmp_path, genid="1", parent="0")
    original = {"a": 1, "b": 0, "c": 0}
    screen = {"a": 1, "b": 1, "c": 0}
    probe = {"a": 1, "b": 0.6}
    save(run / "select/darwinx.json", {"lineage_gain": 1, "donor": None})
    save(run / "analyze/evidence.json", {"themes": {}, "focus": None, "cluster": {}})
    save(run / "validate/train.json", {"child": screen})
    save(
        run / "validate/promotion.json",
        {
            "screen": compare(original, screen, 0),
            "probe": compare({"a": 1, "b": 0}, probe, 0),
            "probe_rates": probe,
            "confirmed": True,
        },
    )
    DarwinXRecord().annotate({"status": "complete", "valid_parent": True, "selection_eligible": True}, ctx)
    node = read(run / "record/node.json")
    assert node["rates"] == {**probe, "c": 0}
    assert node["lineage_gain"] == pytest.approx(1.6)
    assert not node["lesson"]["worked"]
    plan = choose([node], {"1"}, random.Random(0), 0, False)
    noisy = {"a": 0, "b": 0.6, "c": 0}
    baseline = protected_baseline(noisy, plan)
    assert not compare(baseline, node["rates"], 0)["eligible"]
    assert not compare(baseline, {**noisy, "c": 1}, 0)["eligible"]


@pytest.mark.parametrize("phase", ["combined", "refined"])
def test_modular_integration_veto_never_applies_an_unapproved_patch(tmp_path, monkeypatch, phase):
    from library.mutate import modular_rsi

    def screen(checkout, ctx, root, *args):
        if root.name == phase:
            raise ValueError("incompatible changes")
        return "unapproved", []

    monkeypatch.setattr(modular_rsi, "screen", screen)
    monkeypatch.setattr(modular_rsi, "review", lambda *a: {"retire": ["tools"]})
    ctx = SimpleNamespace(config={"review_timeout_s": 5})
    selected = [policy_update("agent_loop"), policy_update("tools")]
    assert modular_rsi.integrate(tmp_path, ctx, tmp_path, selected, ["a"], []) == ([], "")
    assert read(tmp_path / "integration-rejection.json")["reason"] == "incompatible changes"


def test_variant_snapshot_and_evolved_reviewer_use_committed_code(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True)

    git("init", "-q")
    (tmp_path / "target").mkdir()
    (tmp_path / ".gitattributes").write_text("target/agent export-ignore\n")
    executable = tmp_path / "target/agent"
    executable.write_bytes(b"original\n\0")
    executable.chmod(0o755)
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "seed")
    git("tag", "gen/0")
    executable.write_text("unreviewed change")
    ctx = SimpleNamespace(parent="0", config={"use_evolved_agent": True})
    with review_checkout(tmp_path, ctx) as reviewer:
        assert (reviewer / "target/agent").read_bytes() == b"original\n\0"
    assert not reviewer.exists()
    assert executable.read_text() == "unreviewed change"
    relative = Path("artifacts/generations/0/meta-harness")
    stale = tmp_path / relative / "target/stale"
    stale.parent.mkdir(parents=True)
    stale.write_text("proposer artifact")
    index = publish(tmp_path, tmp_path, relative, "0", None, {"a": 1}, [trial("a", 1)])
    actual = tmp_path / index["source"]
    assert [f.name for f in actual.iterdir()] == ["agent"]
    assert (actual / "agent").read_bytes() == b"original\n\0"
    assert (actual / "agent").stat().st_mode & 0o100
    assert not (tmp_path / index["traces"]).is_symlink()
    assert stale.read_text() == "proposer artifact"


def test_modular_policy_diff_preserves_unrelated_config_and_comments(tmp_path):
    file = tmp_path / MINI
    file.parent.mkdir(parents=True)
    suffix = "  # keep this comment\n  instance_template: |\n    {{ task }}\nmodel:\n  name: 'unchanged'\n"
    source = "agent:\n  system_template: |\n    base system\n" + suffix
    file.write_text(source)
    compose(tmp_path, [policy_update("tools")])
    once = file.read_text()
    assert once.endswith("    base system\n" + suffix)
    compose(tmp_path, [policy_update("tools")])
    assert file.read_text() == once
    file.write_text("agent:\n  system_template: seed  # retained\n" + suffix)
    compose(tmp_path, [policy_update("tools")])
    assert file.read_text().endswith("  # retained\n" + suffix)
