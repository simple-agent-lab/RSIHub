import json
from pathlib import Path

import pytest
from conftest import git, init_recipe_with_local_inputs

from evolve.config import load_config, surface_lists
from evolve.evaluation import ContractResolutionContext, resolve_evaluation_contract

EXPECTED_OPERATOR_VARIANTS = {
    "aevolve": ("greedy", "harbor", "aevolve", "hillclimb"),
    "aevolve_miniswe": ("greedy", "harbor", "aevolve", "hillclimb"),
    "ahe": ("ahe_latest", "harbor", "ahe", "ahe_artifact_valid"),
    "gepa": ("pareto", "harbor", "gepa", "parent_eligible"),
    "gepa_miniswe": ("pareto", "harbor", "gepa", "parent_eligible"),
    "hyperagents": ("score_child_prop", "harbor", "hyperagents", "parent_eligible"),
    "hyperagents_codex": ("score_child_prop", "harbor", "hyperagents", "parent_eligible"),
    "meta_harness": ("meta_harness", "harbor", "meta_harness", "parent_eligible"),
    "meta_harness_codex": ("meta_harness", "harbor", "meta_harness", "parent_eligible"),
    "darwinx": ("darwinx", "harbor", "darwinx", "darwinx"),
    "darwinx_codex": ("darwinx", "harbor", "darwinx", "darwinx"),
    "modular_rsi": ("greedy", "harbor", "modular_rsi", "modular_rsi"),
    "modular_rsi_codex": ("greedy", "harbor", "modular_rsi", "modular_rsi"),
    "rrsi": ("rrsi", "harbor", "rrsi", "rrsi"),
    "rrsi_codex": ("rrsi", "harbor", "rrsi", "rrsi"),
}


@pytest.mark.parametrize(
    ("recipe", "managed_candidate", "expected_surface"),
    [
        ("aevolve", False, ["target/**"]),
        ("aevolve_miniswe", True, ["target/**"]),
        ("ahe", True, ["target/**"]),
        ("gepa", False, ["target/**"]),
        ("gepa_miniswe", True, ["target/src/minisweagent/config/mini.yaml"]),
        ("hyperagents", True, ["target/**", "operators/**"]),
        ("hyperagents_codex", False, ["target/**", "operators/**"]),
        ("meta_harness", True, ["target/**"]),
        ("meta_harness_codex", False, ["target/**"]),
        ("darwinx", True, ["target/**"]),
        ("darwinx_codex", False, ["target/**"]),
        ("modular_rsi", True, ["target/**"]),
        ("modular_rsi_codex", False, ["target/**"]),
        ("rrsi", True, ["target/**"]),
        ("rrsi_codex", False, ["target/**"]),
    ],
)
def test_all_partner_recipes_resolve_the_same_automatic_contract_schema(
    tmp_path: Path,
    recipe: str,
    managed_candidate: bool,
    expected_surface: list[str],
) -> None:
    workspace = init_recipe_with_local_inputs(tmp_path, recipe)
    config = load_config(workspace / "evolve.yaml")
    evaluator = config["evaluator"]
    commit = git(workspace, "rev-parse", "gen/0^{commit}")
    contract = resolve_evaluation_contract(
        ContractResolutionContext(
            workspace=workspace,
            candidate_commit=commit,
            purpose="candidate",
            generation="0",
        )
    )

    repetitions = (
        5
        if recipe in {"darwinx", "darwinx_codex"}
        else 2
        if recipe in {"rrsi", "rrsi_codex", "meta_harness", "meta_harness_codex", "modular_rsi", "modular_rsi_codex"}
        else 1
    )
    assert evaluator["repetitions"] == repetitions
    assert "k" not in evaluator
    assert contract.schema_version == 1
    assert contract.repetitions == repetitions
    assert len(contract.trial_identities) == repetitions * len(contract.task_members)
    assert {trial.repetition for trial in contract.trial_identities} == set(range(repetitions))
    runtime_config = evaluator.get("runtime", {})
    assert "proxy" not in runtime_config
    assert ("candidate" in runtime_config) is managed_candidate
    assert "candidate_runtime" not in evaluator
    runtime = json.loads((workspace / "evaluator/runtime.json").read_text())
    assert contract.runtime_digest == runtime["digest"]
    assert (contract.candidate_dependency_digest is not None) is managed_candidate
    assert surface_lists(workspace)[0] == expected_surface
    assert json.loads((workspace / ".evolve-components.json").read_text())["recipe"] == recipe
    assert json.loads((workspace / "evaluator/dataset.pin").read_text())["digest"]
    for kind, variant in zip(
        ("select", "rollout", "mutate", "gate"),
        EXPECTED_OPERATOR_VARIANTS[recipe],
        strict=True,
    ):
        provenance = (workspace / "operators" / f"{kind}.py").read_text().splitlines()[0]
        assert f"/{kind}/{variant}.py" in provenance
