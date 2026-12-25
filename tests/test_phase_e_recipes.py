import json
from pathlib import Path

from evolve.composition import resolve_builtin_recipe
from evolve.config import RECIPE_NAMES, load_config

ROOT = Path(__file__).resolve().parents[1]
RECIPES = ROOT / "recipes"
SUPPORTED_RECIPES = {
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
    "hyperagents_dsh",
    "meta_harness",
    "meta_harness_codex",
    "darwinx",
    "darwinx_codex",
    "modular_rsi",
    "modular_rsi_codex",
    "rrsi",
    "rrsi_codex",
}
UV_SOURCE_RECIPES = {
    "aevolve_miniswe",
    "ahe",
    "gepa_miniswe",
    "hill_climb",
    "hyperagents",
    "meta_harness",
    "darwinx",
    "modular_rsi",
    "rrsi",
}
LOCAL_MUTATE_RECIPES = {"hyperagents_dsh"}
MAIN_RECIPES = SUPPORTED_RECIPES
TB20_FULL_RECIPES = MAIN_RECIPES - LOCAL_MUTATE_RECIPES
TERMINAL_BENCH_FULL_DATASET = "terminal-bench@2.0"
TERMINAL_BENCH_DSH_DATASET = "terminal-bench-2-30-v1"
CODEX_IMAGE = "evolve-mutate-codex:20260818-codex0146"
MINISWE_IMAGE = "evolve-mutate-app:20260724-tools-mswe245"


def _config(name: str) -> str:
    return (RECIPES / name / "evolve.yaml").read_text()


def _parsed_config(name: str) -> dict[str, object]:
    return load_config(RECIPES / name / "evolve.yaml")


def _operator_config(name: str, stage: str) -> dict[str, object]:
    return resolve_builtin_recipe(name).operators[stage].config


def test_main_recipes_share_terminal_bench_and_explicit_mutate_images() -> None:
    for name in MAIN_RECIPES:
        config = _parsed_config(name)
        expected_dataset = TERMINAL_BENCH_DSH_DATASET if name in LOCAL_MUTATE_RECIPES else TERMINAL_BENCH_FULL_DATASET
        assert config["evaluator"]["dataset"] == expected_dataset
        mutate = _operator_config(name, "mutate")
        if name in LOCAL_MUTATE_RECIPES:
            assert mutate["runner"] == "local"
            assert "image" not in mutate
            continue
        expected_image = MINISWE_IMAGE if name == "hyperagents" else CODEX_IMAGE
        assert mutate["image"] == expected_image


def test_all_recipes_are_recipe_artifacts_only() -> None:
    recipe_names = tuple(path.name for path in sorted(RECIPES.iterdir()) if path.is_dir())
    assert set(recipe_names) == set(RECIPE_NAMES)
    assert set(RECIPE_NAMES) == SUPPORTED_RECIPES
    for name in RECIPE_NAMES:
        recipe = RECIPES / name
        assert (recipe / "evolve.yaml").is_file()
        assert (recipe / "README.md").is_file()
        assert {path.name for path in recipe.iterdir()} <= {
            "README.md",
            "dataset-manifest.json",
            "evolve.yaml",
            "notes.md",
            "prepare_dataset.py",
            "evaluator",
            "sealed",
        }
        config = _config(name)
        for section in ("experiment:", "target:", "surface:", "operators:", "evaluator:"):
            assert section in config
        top_level_sections = [line.split(":", 1)[0] for line in config.splitlines() if line and not line[0].isspace()]
        expected = ["experiment", "target", "surface", "operators"]
        if "execution_runtime:" in config:
            expected.append("execution_runtime")
        expected.append("evaluator")
        assert top_level_sections == expected


def test_supported_recipes_use_harbor_and_method_mutate() -> None:
    expected_operators = {
        "aevolve": {
            "select": "greedy",
            "rollout": "harbor",
            "analyze": "failure_patterns",
            "mutate": "aevolve",
            "gate": "hillclimb",
            "record": "jsonl",
        },
        "aevolve_miniswe": {
            "select": "greedy",
            "rollout": "harbor",
            "analyze": "failure_patterns",
            "mutate": "aevolve",
            "gate": "hillclimb",
            "record": "jsonl",
        },
        "ahe": {
            "select": "ahe_latest",
            "rollout": "harbor",
            "analyze": "ahe",
            "mutate": "ahe",
            "gate": "ahe_artifact_valid",
            "record": "jsonl",
        },
        "ahe_codex": {
            "select": "ahe_latest",
            "rollout": "harbor",
            "analyze": "ahe",
            "mutate": "ahe",
            "gate": "ahe_artifact_valid",
            "record": "jsonl",
        },
        "gepa": {
            "select": "pareto",
            "rollout": "harbor",
            "analyze": "gepa",
            "mutate": "gepa",
            "validate": "minibatch_improvement",
            "gate": "parent_eligible",
            "record": "gepa",
        },
        "gepa_miniswe": {
            "select": "pareto",
            "rollout": "harbor",
            "analyze": "gepa",
            "mutate": "gepa",
            "validate": "minibatch_improvement",
            "gate": "parent_eligible",
            "record": "gepa",
        },
        "hill_climb": {
            "select": "greedy",
            "rollout": "harbor",
            "analyze": "failure_patterns",
            "mutate": "hyperagents",
            "gate": "hillclimb",
            "record": "jsonl",
        },
        "hill_climb_codex": {
            "select": "greedy",
            "rollout": "harbor",
            "analyze": "failure_patterns",
            "mutate": "hyperagents",
            "gate": "hillclimb",
            "record": "jsonl",
        },
        "hyperagents": {
            "select": "score_child_prop",
            "rollout": "harbor",
            "analyze": "trace_browser",
            "mutate": "hyperagents",
            "validate": "hyperagents",
            "gate": "parent_eligible",
            "record": "hyperagents",
        },
        "hyperagents_codex": {
            "select": "score_child_prop",
            "rollout": "harbor",
            "analyze": "trace_browser",
            "mutate": "hyperagents",
            "validate": "hyperagents",
            "gate": "parent_eligible",
            "record": "hyperagents",
        },
        "hyperagents_dsh": {
            "select": "score_child_prop",
            "rollout": "parent_evaluation",
            "analyze": "trace_browser",
            "mutate": "hyperagents",
            "validate": "node_check",
            "gate": "parent_eligible",
            "record": "hyperagents",
        },
    }
    for method in ("meta_harness", "darwinx", "modular_rsi"):
        for suffix in ("", "_codex"):
            expected_operators[method + suffix] = dict(
                select="greedy" if method == "modular_rsi" else method,
                rollout="harbor",
                analyze=method,
                mutate=method,
                validate=method,
                gate="parent_eligible" if method == "meta_harness" else method,
                record=method,
            )
    for rrsi_rcp in ("rrsi", "rrsi_codex"):
        expected_operators[rrsi_rcp] = dict(
            select="rrsi",
            rollout="harbor",
            analyze="rrsi",
            mutate="rrsi",
            validate="rrsi",
            gate="rrsi",
            record="rrsi",
        )
    for name in SUPPORTED_RECIPES:
        resolved = resolve_builtin_recipe(name)
        config = resolved.config
        assert config["evaluator"]["engine"] == "harbor"
        assert any(path.startswith("target/") for path in config["surface"]["include"])
        assert {stage: binding.name for stage, binding in resolved.operators.items()} == expected_operators[name]
        mutate = resolved.operators["mutate"].config
        assert "evolve_tools" not in mutate
        if name in {"aevolve", "aevolve_miniswe"}:
            if name == "aevolve":
                assert config["target"]["seed"] == "builtin-codex"
                assert mutate["evolve_memory"] is False
            else:
                assert config["target"]["revision"] == "388da74aad620a384ab47669b17c52133e30e7c3"
                assert mutate["evolve_memory"] is True
                assert mutate["prompt_path"] == "target/src/minisweagent/config/mini.yaml"
                assert mutate["required_placeholders"] == ["{{task}}"]
            assert resolved.operators["select"].config["tie_break"] == "latest"
            assert resolved.operators["rollout"].config["task_sampling"] == "epoch_shuffle"
            assert resolved.operators["rollout"].config["collect_skill_drafts"] is True
            assert mutate["trajectory_only"] is False
            assert mutate["enforce_layer_scope"] is True
            assert mutate["evolve_prompts"] is True
            assert mutate["evolve_skills"] is True
            assert resolved.operators["gate"].config["strict"] is False
        elif name in {"gepa", "gepa_miniswe"}:
            assert resolved.operators["select"].config["use_merge"] is True
            assert resolved.operators["select"].config["max_merge_invocations"] == 5
            assert resolved.operators["rollout"].config["task_sampling"] == "epoch_shuffle"
            assert resolved.operators["rollout"].config["budget_tasks"] == 5
            assert resolved.operators["rollout"].config["skip_perfect_score"] is True
            if name == "gepa":
                assert resolved.operators["analyze"].config["components"] == {
                    "system_prompt": ["target/prompt.md"],
                    "task_execution_skill": ["target/skills/task-execution"],
                }
            else:
                assert config["target"]["revision"] == "388da74aad620a384ab47669b17c52133e30e7c3"
                assert resolved.operators["analyze"].config["components"] == {
                    "system_template": ["target/src/minisweagent/config/mini.yaml#agent.system_template"],
                    "instance_template": ["target/src/minisweagent/config/mini.yaml#agent.instance_template"],
                    "observation_template": ["target/src/minisweagent/config/mini.yaml#model.observation_template"],
                    "format_error_template": ["target/src/minisweagent/config/mini.yaml#model.format_error_template"],
                }
                assert resolved.operators["mutate"].config["required_placeholders"] == {
                    "instance_template": ["{{task}}"],
                    "format_error_template": ["{{error}}"],
                }
            assert resolved.operators["mutate"].config["enforce_component_scope"] is True
            assert resolved.operators["mutate"].config["skip_perfect_score"] is True
            assert resolved.operators["validate"].config["criterion"] == "strict"
            assert resolved.operators["validate"].config["incomplete_policy"] == "paired_valid"
        elif name in {"ahe", "hyperagents", "rrsi", "meta_harness", "darwinx", "modular_rsi"}:
            assert config["target"]["revision"] == "388da74aad620a384ab47669b17c52133e30e7c3"
            assert mutate["agent"] == (
                "evolve.integrations.harbor.miniswe_task_file:InstalledMiniSweAgent"
                if name == "hyperagents"
                else "codex"
            )
            if name == "hyperagents":
                assert mutate["editable_mutate_agent_source"] == "operators/mutate_agent"
        elif name == "hyperagents_dsh":
            assert config["target"]["seed"] == "builtin-dsh"
            assert mutate["runner"] == "local"
            assert mutate["command"] == "python3 target/runners/mutate_local.py"
            assert "agent" not in mutate
        else:
            assert mutate["agent"] == "codex"


def test_codex_mutates_use_the_preinstalled_codex_image() -> None:
    for name in MAIN_RECIPES - {"hyperagents"} - LOCAL_MUTATE_RECIPES:
        assert _operator_config(name, "mutate")["image"] == CODEX_IMAGE


def test_all_tb20_recipes_share_deterministic_pinned_full_split() -> None:
    reference = json.loads((ROOT / "docs/data/terminal-bench-2.0-split.json").read_text())
    expected_split = {
        "counts": reference["counts"],
        "seed": reference["seed"],
        "membership_sha256": reference["membership_sha256"],
    }
    assert expected_split["counts"] == {"train": 50, "gate": 19, "sealed": 20}
    assert expected_split["seed"] == 0
    for name in sorted(TB20_FULL_RECIPES):
        recipe = _parsed_config(name)
        evaluator = recipe["evaluator"]
        assert isinstance(evaluator, dict)
        assert evaluator["dataset"] == TERMINAL_BENCH_FULL_DATASET
        assert evaluator["split"] == expected_split
        assert "task_scope" not in evaluator
        assert evaluator["sampling"] == "static"
        assert evaluator["tasks_per_round"] == 19
        assert evaluator["anchor"] == {"final": True, "every_rounds": 0}
        assert evaluator["repetitions"] == (
            5
            if name in {"darwinx", "darwinx_codex"}
            else 2
            if name in {"rrsi", "rrsi_codex", "meta_harness", "meta_harness_codex", "modular_rsi", "modular_rsi_codex"}
            else 1
        )
        assert "k" not in evaluator
        assert _operator_config(name, "mutate")["expose_gate_data"] is False

    for name in ("ahe", "ahe_codex"):
        ahe_analyze = _operator_config(name, "analyze")
        assert ahe_analyze["max_tasks"] == 50
        assert ahe_analyze["history_source"] == "rollouts"
        assert ahe_analyze["synthesize_overview"] is True
        ahe_rollout = _operator_config(name, "rollout")
        assert ahe_rollout["budget_tasks"] == 50
        assert ahe_rollout["task_sampling"] == "head"

    for name in ("hyperagents", "hyperagents_codex", "hill_climb", "hill_climb_codex"):
        rollout = _operator_config(name, "rollout")
        assert rollout["budget_tasks"] == 50
        assert rollout["task_sampling"] == "head"

    dsh = _parsed_config("hyperagents_dsh")["evaluator"]
    assert isinstance(dsh, dict)
    assert dsh["dataset"] == TERMINAL_BENCH_DSH_DATASET
    assert "split" not in dsh
    assert dsh["task_scope"] == "full"
    assert dsh["tasks_per_round"] == 30


def test_supported_uv_recipes_enable_inline_candidate_runtime_and_task_retry() -> None:
    for name in UV_SOURCE_RECIPES:
        evaluator = _parsed_config(name)["evaluator"]
        assert isinstance(evaluator, dict)
        assert evaluator["runtime"]["candidate"] == {
            "variant": "uv",
            "project": "target",
            "python": "3.12",
        }
        assert "candidate_runtime" not in evaluator
        assert evaluator["max_retries"] == 1
        assert evaluator["benchmark_timeout_is_zero"] is True


def test_shared_optimization_recipes_use_native_candidate_agent_timeout() -> None:
    for name in ("ahe", "hyperagents"):
        evaluator = _parsed_config(name)["evaluator"]
        assert isinstance(evaluator, dict)
        assert evaluator["agent_timeout_multiplier"] == 1


def test_all_explicit_recipe_retry_and_multiplier_values_are_one() -> None:
    def walk(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if "retry" in key or "retries" in key or "multiplier" in key:
                    expected = 2 if key == "debugger_max_retries" else 1
                    assert item == expected, f"{key} must be {expected}, got {item!r}"
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    for name in RECIPE_NAMES:
        config = _parsed_config(name)
        walk(config)
        assert "infra_repair_attempts" not in _config(name)


def test_miniswe_targets_and_mutators_use_the_benchmark_models() -> None:
    expected_model = "openai/gpt-5.4-2026-03-05"
    for name in (
        "aevolve_miniswe",
        "ahe",
        "gepa_miniswe",
        "hill_climb",
        "rrsi",
        "meta_harness",
        "darwinx",
        "modular_rsi",
    ):
        config = _parsed_config(name)
        mutate = _operator_config(name, "mutate")
        assert mutate["model"] == "gpt-5.4"
        evaluator = config["evaluator"]
        assert isinstance(evaluator, dict)
        assert evaluator["model"] == expected_model
    hyperagents_config = _parsed_config("hyperagents")
    assert _operator_config("hyperagents", "mutate")["model"] == expected_model
    assert hyperagents_config["evaluator"]["model"] == expected_model


def test_mutate_image_provides_harbor_workspace_parent() -> None:
    dockerfile = ROOT / "containers" / "mutate" / "Dockerfile"
    contents = dockerfile.read_text()
    assert contents.startswith(
        "FROM ubuntu:24.04@sha256:4fbb8e6a8395de5a7550b33509421a2bafbc0aab6c06ba2cef9ebffbc7092d90"
    )
    assert "ARG MINISWE_VERSION=2.4.5" in contents
    assert "ARG SOURCE_REVISION=unknown" in contents
    assert "WORKDIR /app" in contents
    assert "\n        python3 \\" in contents
    assert "\n        python-is-python3 \\" in contents
    assert '"mini-swe-agent==${MINISWE_VERSION}"' in contents
    assert 'io.evolve.miniswe.version="${MINISWE_VERSION}"' in contents
    assert 'org.opencontainers.image.revision="${SOURCE_REVISION}"' in contents
    assert "git config --system --add safe.directory /app/task/workspace" in contents
    for package in ("git", "jq", "python3", "python-is-python3", "ripgrep", "rsync"):
        assert f"        {package} \\" in contents
    assert 'uv tool install --python 3.13 --with fastapi --with orjson "mini-swe-agent==${MINISWE_VERSION}"' in contents
    assert "COPY uv-wrapper /root/.local/bin/uv" in contents

    wrapper = (dockerfile.parent / "uv-wrapper").read_text()
    assert '"$1" = "tool"' in wrapper
    assert '"$2" = "install"' in wrapper
    assert 'version="${EVOLVE_MINISWE_VERSION:-2.4.5}"' in wrapper
    assert 'uv-real tool install --python 3.13 --with fastapi --with orjson "mini-swe-agent==$version"' in wrapper


def test_mutate_required_tools_match_tier_zero_contract() -> None:
    tools = (ROOT / "containers" / "mutate" / "required-tools.txt").read_text().splitlines()
    assert tools == [
        "bash",
        "git",
        "curl",
        "diff",
        "file",
        "find",
        "jq",
        "patch",
        "python",
        "rg",
        "rsync",
        "sed",
        "tree",
        "uv",
        "mini-swe-agent",
    ]


def test_codex_mutate_image_pins_the_mutator_cli_version() -> None:
    dockerfile = (ROOT / "containers" / "mutate-codex" / "Dockerfile").read_text()
    assert (
        "FROM node:22-bookworm-slim@sha256:f32b81066cde10a75dbac96646099533316d94bac4150c55da1636e1f0ffdc46"
        in dockerfile
    )
    assert (
        "ARG RUNTIME_BASE=ubuntu:24.04@sha256:4fbb8e6a8395de5a7550b33509421a2bafbc0aab6c06ba2cef9ebffbc7092d90"
        in dockerfile
    )
    assert "ARG INSTALL_TOOLS=1" in dockerfile
    assert "ARG CODEX_VERSION=0.146.0" in dockerfile
    assert 'npm install --global "@openai/codex@${CODEX_VERSION}"' in dockerfile
    assert dockerfile.count("&& codex --version") == 2
    assert "COPY --from=codex-build /usr/local/bin/node /usr/local/bin/node" in dockerfile
    assert 'io.evolve.codex.version="${CODEX_VERSION}"' in dockerfile
    assert "git config --system --add safe.directory /app/task/workspace" in dockerfile


def test_ahe_recipe_matches_reported_miniswe_target_limits() -> None:
    recipe = _parsed_config("ahe")
    assert _operator_config("ahe", "mutate")["agent_kwargs"] == {"reasoning_effort": "xhigh"}
    assert recipe["evaluator"]["agent_env"]["MINISWE_REASONING_EFFORT"] == "high"
    assert recipe["evaluator"]["agent_env"]["MINISWE_COST_LIMIT"] == "3.0"
    assert recipe["evaluator"]["agent_env"]["MINISWE_MAX_OUTPUT_LIMIT"] == "10000"


def test_hyperagents_recipe_matches_reported_miniswe_target_limits() -> None:
    recipe = _parsed_config("hyperagents")
    mutate = _operator_config("hyperagents", "mutate")
    assert mutate["agent"] == "evolve.integrations.harbor.miniswe_task_file:InstalledMiniSweAgent"
    assert mutate["editable_mutate_agent_source"] == "operators/mutate_agent"
    assert mutate["agent_kwargs"] == {
        "reasoning_effort": "high",
        "cost_limit": 0,
        "max_tokens": 64_000,
    }
    assert "budget_usd" not in recipe["experiment"]
    assert recipe["evaluator"]["agent_env"] == {
        "MINISWE_COST_LIMIT": "3.0",
        "MINISWE_ENV_TIMEOUT": "30",
        "MINISWE_MAX_OUTPUT_LIMIT": "10000",
        "MINISWE_REASONING_EFFORT": "high",
        "MINISWE_STEP_LIMIT": "100",
    }


def test_benchmark_mutators_use_codex_xhigh() -> None:
    for name in MAIN_RECIPES - {"hyperagents"} - LOCAL_MUTATE_RECIPES:
        mutate = _operator_config(name, "mutate")
        assert mutate["agent"] == "codex"
        assert mutate["model"] == "gpt-5.4"
        assert mutate["agent_kwargs"] == {"reasoning_effort": "xhigh"}


def test_recipe_retry_and_partial_floor_defaults_remain_method_specific() -> None:
    for name in (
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
        "hyperagents_dsh",
    ):
        evaluator = _parsed_config(name)["evaluator"]
        assert evaluator["max_retries"] == 1
        assert evaluator["partial_floor"] == 0.8


def test_harbor_evaluator_accepts_validated_runtime_concurrency_override() -> None:
    contents = (ROOT / "scaffolds/evaluators/harbor/engine.sh").read_text()
    assert "EVOLVE_HARBOR_N_CONCURRENT_OVERRIDE" in contents
    assert "invalid EVOLVE_HARBOR_N_CONCURRENT_OVERRIDE" in contents
