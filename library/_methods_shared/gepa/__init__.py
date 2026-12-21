"""Shared configuration and filesystem helpers for GEPA operators."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .components import (
    ComponentSpec,
    ScopeCheckResult,
    apply_component_merge,
    component_file_paths,
    component_specs,
    dump_yaml_clean,
    load_merge_plan,
    merge_plan_path,
    normalize_required_placeholders,
    parse_component_spec,
    read_component_snapshot,
    required_placeholders_for_components,
    verify_component_scope,
)
from .merge import (
    ancestors_of,
    build_lineage,
    plan_pareto_merge,
)

__all__ = [
    "ComponentSpec",
    "ScopeCheckResult",
    "ancestors_of",
    "apply_component_merge",
    "build_lineage",
    "component_file_paths",
    "component_paths",
    "component_specs",
    "dump_yaml_clean",
    "load_merge_plan",
    "merge_plan_path",
    "normalize_components",
    "normalize_required_placeholders",
    "parse_component_spec",
    "path_in_scopes",
    "plan_pareto_merge",
    "read_component_snapshot",
    "read_json",
    "required_placeholders_for_components",
    "selected_component_names",
    "verify_component_scope",
]


def read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def component_paths(config: dict[str, Any]) -> dict[str, list[str]]:
    return normalize_components(config.get("components"))


def normalize_components(raw: object) -> dict[str, list[str]]:
    """Normalize one public component mapping for config validation and runtime use."""

    if not isinstance(raw, dict) or not raw:
        raise ValueError("GEPA requires a non-empty components mapping")
    normalized: dict[str, list[str]] = {}
    for raw_name, raw_paths in raw.items():
        name = str(raw_name).strip()
        values = raw_paths if isinstance(raw_paths, list) else [raw_paths]
        if not name or not values:
            raise ValueError("each GEPA component must map to one or more relative paths")
        paths: list[str] = []
        for value in values:
            spec = parse_component_spec(value)
            paths.append(spec.raw)
        normalized[name] = paths
    return normalized


def selected_component_names(config: dict[str, Any], genid: str) -> list[str]:
    names = list(component_paths(config))
    strategy = str(config.get("component_strategy") or "round_robin")
    if strategy == "all":
        return names
    if strategy != "round_robin":
        raise ValueError("component_strategy must be 'round_robin' or 'all'")
    match = re.search(r"\d+", genid)
    generation = int(match.group()) if match else 1
    return [names[(max(generation, 1) - 1) % len(names)]]


def path_in_scopes(path: str, scopes: list[str]) -> bool:
    normalized = Path(path).as_posix().rstrip("/")
    for scope in scopes:
        spec = parse_component_spec(scope)
        if spec.is_yaml_field:
            if normalized == spec.path:
                return True
        elif normalized == spec.path or normalized.startswith(spec.path + "/"):
            return True
    return False
