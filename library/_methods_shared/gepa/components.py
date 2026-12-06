"""Component specs (file/dir or YAML field), scope verification, and deterministic merge."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class ComponentSpec:
    """One normalized GEPA component target: a file/dir path or a YAML dotted key."""

    raw: str
    path: str
    yaml_key: tuple[str, ...] | None = None

    @property
    def is_yaml_field(self) -> bool:
        return self.yaml_key is not None

    @property
    def yaml_key_dotted(self) -> str | None:
        return ".".join(self.yaml_key) if self.yaml_key is not None else None


@dataclass(frozen=True)
class ScopeCheckResult:
    ok: bool
    violations: list[str]
    details: dict[str, Any]


class _LiteralBlockDumper(yaml.SafeDumper):
    """PyYAML SafeDumper that formats multiline strings as readable literal blocks."""


def _represent_str(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


_LiteralBlockDumper.add_representer(str, _represent_str)


def dump_yaml_clean(data: dict[str, Any]) -> str:
    return yaml.dump(
        data,
        Dumper=_LiteralBlockDumper,
        sort_keys=False,
        allow_unicode=True,
        width=10000,
    )


def parse_component_spec(raw: str) -> ComponentSpec:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("each GEPA component must map to one or more relative paths")
    text = raw.strip()
    if "#" in text:
        raw_path, raw_key = text.split("#", 1)
        relative = Path(raw_path.strip())
        if relative.is_absolute() or ".." in relative.parts or relative.as_posix() in {"", "."}:
            raise ValueError("GEPA component path must be checkout-relative")
        normalized_path = relative.as_posix().rstrip("/")
        if not normalized_path.lower().endswith((".yaml", ".yml")):
            raise ValueError("GEPA YAML field component must target a .yaml or .yml file")
        if "#" in raw_key or not raw_key.strip():
            raise ValueError("GEPA YAML field component must specify a non-empty dotted key")
        segments = tuple(part.strip() for part in raw_key.strip().split("."))
        if not segments or any(not part for part in segments):
            raise ValueError("GEPA YAML field key must not contain empty segments")
        canonical = f"{normalized_path}#{'.'.join(segments)}"
        return ComponentSpec(raw=canonical, path=normalized_path, yaml_key=segments)

    relative = Path(text)
    if relative.is_absolute() or ".." in relative.parts or relative.as_posix() in {"", "."}:
        raise ValueError("GEPA component path must be checkout-relative")
    normalized_path = relative.as_posix().rstrip("/")
    return ComponentSpec(raw=normalized_path, path=normalized_path, yaml_key=None)


def component_specs(components: Mapping[str, list[str]]) -> dict[str, list[ComponentSpec]]:
    return {name: [parse_component_spec(item) for item in items] for name, items in components.items()}


def component_file_paths(specs: list[str]) -> list[str]:
    return list(dict.fromkeys(parse_component_spec(item).path for item in specs))


def get_yaml_field(data: Any, key_path: tuple[str, ...]) -> tuple[bool, Any]:
    cursor = data
    for segment in key_path:
        if not isinstance(cursor, Mapping) or segment not in cursor:
            return False, None
        cursor = cursor[segment]
    return True, cursor


def set_yaml_field(data: dict[str, Any], key_path: tuple[str, ...], value: Any) -> None:
    cursor: dict[str, Any] = data
    for segment in key_path[:-1]:
        existing = cursor.get(segment)
        if not isinstance(existing, dict):
            existing = {}
            cursor[segment] = existing
        cursor = existing
    cursor[key_path[-1]] = value


def delete_yaml_field(data: dict[str, Any], key_path: tuple[str, ...]) -> None:
    cursor: Any = data
    for segment in key_path[:-1]:
        if not isinstance(cursor, dict) or segment not in cursor:
            return
        cursor = cursor[segment]
    if isinstance(cursor, dict):
        cursor.pop(key_path[-1], None)


def _git_run(repo_root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        check=False,
    )


def git_show_bytes(repo_root: Path, ref: str, rel_path: str) -> bytes | None:
    result = _git_run(repo_root, "show", f"{ref}:{rel_path}")
    if result.returncode != 0:
        return None
    return result.stdout


def git_show_text(repo_root: Path, ref: str, rel_path: str) -> str | None:
    raw = git_show_bytes(repo_root, ref, rel_path)
    if raw is None:
        return None
    return raw.decode("utf-8")


def git_tree_blobs(repo_root: Path, ref: str, rel_path: str) -> dict[str, tuple[str, str]]:
    """Return {posix_path: (mode, blob_sha)} for a file or directory at ref."""
    result = _git_run(repo_root, "ls-tree", "-r", "-z", ref, "--", rel_path)
    if result.returncode != 0:
        return {}
    entries: dict[str, tuple[str, str]] = {}
    for raw_entry in result.stdout.split(b"\x00"):
        if not raw_entry:
            continue
        header, _, path_bytes = raw_entry.partition(b"\t")
        parts = header.decode("utf-8", errors="replace").split()
        if len(parts) < 3 or not path_bytes:
            continue
        mode, _kind, sha = parts[0], parts[1], parts[2]
        entries[path_bytes.decode("utf-8")] = (mode, sha)
    return dict(sorted(entries.items()))


def read_component_snapshot(
    repo_root: Path,
    ref: str,
    components: Mapping[str, list[str]],
) -> dict[str, list[dict[str, Any]]] | None:
    """Capture a canonical semantic snapshot of all components at a git ref.

    Returns None if the git ref itself cannot be resolved.
    """
    check_ref = _git_run(repo_root, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if check_ref.returncode != 0:
        return None

    yaml_cache: dict[str, dict[str, Any] | None] = {}

    def _load_yaml(rel_path: str) -> dict[str, Any] | None:
        if rel_path not in yaml_cache:
            text = git_show_text(repo_root, ref, rel_path)
            if text is None:
                yaml_cache[rel_path] = None
            else:
                try:
                    loaded = yaml.safe_load(text)
                except yaml.YAMLError:
                    yaml_cache[rel_path] = None
                else:
                    yaml_cache[rel_path] = loaded if isinstance(loaded, dict) else None
        return yaml_cache[rel_path]

    snapshot: dict[str, list[dict[str, Any]]] = {}
    for name, raw_specs in components.items():
        items: list[dict[str, Any]] = []
        for raw in raw_specs:
            spec = parse_component_spec(raw)
            if spec.yaml_key is not None:
                data = _load_yaml(spec.path)
                found, value = get_yaml_field(data, spec.yaml_key) if data is not None else (False, None)
                items.append(
                    {
                        "kind": "yaml_field",
                        "path": spec.path,
                        "key": list(spec.yaml_key),
                        "exists": found,
                        "value": value,
                    }
                )
            else:
                blobs = {path: sha for path, (_mode, sha) in git_tree_blobs(repo_root, ref, spec.path).items()}
                items.append({"kind": "git_tree", "path": spec.path, "blobs": blobs})
        snapshot[name] = items
    return snapshot


def _is_key_allowed(key_path: tuple[str, ...], allowed: set[tuple[str, ...]]) -> bool:
    return any(
        key_path == target or (len(key_path) > len(target) and key_path[: len(target)] == target) for target in allowed
    )


def _diff_yaml_disallowed(
    before: Any,
    after: Any,
    prefix: tuple[str, ...],
    allowed: set[tuple[str, ...]],
    disallowed: list[str],
) -> None:
    if prefix and _is_key_allowed(prefix, allowed):
        return
    if isinstance(before, Mapping) and isinstance(after, Mapping):
        for key in sorted(set(before) | set(after), key=str):
            child_prefix = (*prefix, str(key))
            if _is_key_allowed(child_prefix, allowed):
                continue
            if key not in before:
                disallowed.append(f"added YAML key `{'.'.join(child_prefix)}`")
            elif key not in after:
                disallowed.append(f"removed YAML key `{'.'.join(child_prefix)}`")
            else:
                _diff_yaml_disallowed(before[key], after[key], child_prefix, allowed, disallowed)
        return
    if before != after:
        label = ".".join(prefix) if prefix else "<root>"
        disallowed.append(f"modified YAML key `{label}`")


def normalize_required_placeholders(raw: object) -> list[str] | dict[str, list[str]]:
    """Accept either a flat list[str] (legacy) or a per-component dict[str, list[str]]."""
    if raw is None:
        return []
    if isinstance(raw, list):
        if not all(isinstance(item, str) and item for item in raw):
            raise ValueError("required_placeholders list entries must be non-empty strings")
        return list(raw)
    if isinstance(raw, dict):
        normalized: dict[str, list[str]] = {}
        for raw_name, raw_values in raw.items():
            name = str(raw_name).strip()
            values = raw_values if isinstance(raw_values, list) else [raw_values]
            if not name or not all(isinstance(item, str) and item for item in values):
                raise ValueError("required_placeholders mapping must map component names to non-empty strings")
            normalized[name] = list(values)
        return normalized
    raise ValueError("required_placeholders must be a list of strings or a mapping of component names to strings")


def required_placeholders_for_components(
    configured: object,
    selected_names: list[str],
    focus_specs: list[ComponentSpec],
) -> list[str]:
    normalized = normalize_required_placeholders(configured)
    placeholders: list[str] = []
    if isinstance(normalized, list):
        placeholders.extend(normalized)
    else:
        for name in selected_names:
            for item in normalized.get(name, []):
                if item not in placeholders:
                    placeholders.append(item)
    file_paths = [spec.path for spec in focus_specs if not spec.is_yaml_field]
    if any(p == "target/prompt.md" or p.startswith("target/prompt.md/") for p in file_paths):
        if "{{ instruction }}" not in placeholders:
            placeholders.append("{{ instruction }}")
    return placeholders


def _path_matches_spec(changed: str, spec: ComponentSpec) -> bool:
    normalized = Path(changed.rstrip("/")).as_posix()
    if spec.is_yaml_field:
        return normalized == spec.path
    return normalized == spec.path or normalized.startswith(spec.path + "/")


def verify_component_scope(
    *,
    checkout: Path,
    parent_ref: str,
    changed_paths: list[str],
    selected_specs: list[ComponentSpec],
    required_placeholders: list[str] | None = None,
) -> ScopeCheckResult:
    """Strictly verify that candidate edits stayed within the selected component(s)."""
    violations: list[str] = []
    yaml_allowed: dict[str, set[tuple[str, ...]]] = {}
    for spec in selected_specs:
        if spec.yaml_key is not None:
            yaml_allowed.setdefault(spec.path, set()).add(spec.yaml_key)

    out_of_scope_paths: list[str] = []
    for path in changed_paths:
        if not any(_path_matches_spec(path, spec) for spec in selected_specs):
            out_of_scope_paths.append(path)
    if out_of_scope_paths:
        violations.append("modified paths outside selected component scope: " + ", ".join(sorted(out_of_scope_paths)))

    yaml_violations: dict[str, list[str]] = {}
    yaml_field_texts: list[str] = []
    for yaml_path, allowed_keys in yaml_allowed.items():
        normalized_changed = {Path(p.rstrip("/")).as_posix() for p in changed_paths}
        if yaml_path not in normalized_changed:
            continue
        file_violations: list[str] = []
        child_file = checkout / yaml_path
        if not child_file.is_file():
            file_violations.append(f"selected YAML component file missing or deleted: {yaml_path}")
            yaml_violations[yaml_path] = file_violations
            violations.extend(file_violations)
            continue
        try:
            child_data = yaml.safe_load(child_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            file_violations.append(f"invalid YAML in `{yaml_path}`: {exc}")
            yaml_violations[yaml_path] = file_violations
            violations.extend(file_violations)
            continue
        if not isinstance(child_data, dict):
            file_violations.append(f"YAML component file `{yaml_path}` must parse to a mapping")
            yaml_violations[yaml_path] = file_violations
            violations.extend(file_violations)
            continue

        parent_text = git_show_text(checkout, parent_ref, yaml_path)
        if parent_text is not None:
            try:
                parent_data = yaml.safe_load(parent_text)
            except yaml.YAMLError:
                parent_data = None
            if isinstance(parent_data, dict):
                _diff_yaml_disallowed(parent_data, child_data, (), allowed_keys, file_violations)

        for key_path in sorted(allowed_keys):
            found, value = get_yaml_field(child_data, key_path)
            if not found:
                file_violations.append(f"selected YAML key `{'.'.join(key_path)}` missing in `{yaml_path}`")
            elif isinstance(value, str):
                yaml_field_texts.append(value)

        if file_violations:
            yaml_violations[yaml_path] = file_violations
            violations.extend(file_violations)

    placeholders = list(required_placeholders or [])
    missing_placeholders: list[str] = []
    if placeholders and changed_paths:
        if yaml_allowed:
            corpus = "\n".join(yaml_field_texts)
            if not corpus:
                # Read current values even if YAML file wasn't changed
                for yaml_path, allowed_keys in yaml_allowed.items():
                    candidate = checkout / yaml_path
                    if candidate.is_file():
                        try:
                            loaded = yaml.safe_load(candidate.read_text(encoding="utf-8"))
                        except (OSError, yaml.YAMLError):
                            loaded = None
                        if isinstance(loaded, dict):
                            for key_path in sorted(allowed_keys):
                                found, value = get_yaml_field(loaded, key_path)
                                if found and isinstance(value, str):
                                    corpus += "\n" + value
            for placeholder in placeholders:
                if placeholder not in corpus:
                    missing_placeholders.append(placeholder)
        else:
            texts: list[str] = []
            for spec in selected_specs:
                target = checkout / spec.path
                if target.is_file():
                    texts.append(target.read_text(encoding="utf-8", errors="replace"))
                elif target.is_dir():
                    for child in sorted(target.rglob("*")):
                        if child.is_file():
                            texts.append(child.read_text(encoding="utf-8", errors="replace"))
            corpus = "\n".join(texts)
            for placeholder in placeholders:
                if placeholder not in corpus:
                    missing_placeholders.append(placeholder)
        if missing_placeholders:
            violations.append("missing required placeholders in selected component: " + ", ".join(missing_placeholders))

    return ScopeCheckResult(
        ok=not violations,
        violations=violations,
        details={
            "selected_specs": [spec.raw for spec in selected_specs],
            "out_of_scope_paths": sorted(out_of_scope_paths),
            "yaml_violations": yaml_violations,
            "missing_placeholders": missing_placeholders,
        },
    )


def apply_component_merge(
    *,
    repo_root: Path,
    checkout: Path,
    components: Mapping[str, list[str]],
    ancestor: str,
    component_sources: Mapping[str, str],
) -> list[str]:
    """Deterministically materialize merged components from git tags gen/<id> onto checkout."""
    yaml_groups: dict[str, list[tuple[str, ComponentSpec]]] = {}
    file_specs: list[tuple[str, ComponentSpec]] = []

    for comp_name, raw_specs in components.items():
        for raw in raw_specs:
            spec = parse_component_spec(raw)
            if spec.yaml_key is not None:
                yaml_groups.setdefault(spec.path, []).append((comp_name, spec))
            else:
                file_specs.append((comp_name, spec))

    touched_files: list[str] = []
    yaml_ref_cache: dict[tuple[str, str], dict[str, Any]] = {}

    def _load_yaml_ref(ref: str, yaml_path: str) -> dict[str, Any]:
        key = (ref, yaml_path)
        if key not in yaml_ref_cache:
            text = git_show_text(repo_root, ref, yaml_path)
            if text is None:
                raise RuntimeError(f"cannot read `{yaml_path}` from git ref `{ref}` during GEPA merge")
            loaded = yaml.safe_load(text)
            if not isinstance(loaded, dict):
                raise RuntimeError(f"`{yaml_path}` at git ref `{ref}` did not parse to a YAML mapping")
            yaml_ref_cache[key] = loaded
        return yaml_ref_cache[key]

    for yaml_path, entries in yaml_groups.items():
        merged = json.loads(json.dumps(_load_yaml_ref(f"gen/{ancestor}", yaml_path)))
        for comp_name, spec in entries:
            source_id = str(component_sources.get(comp_name, ancestor))
            source_data = _load_yaml_ref(f"gen/{source_id}", yaml_path)
            assert spec.yaml_key is not None
            found, value = get_yaml_field(source_data, spec.yaml_key)
            if found:
                set_yaml_field(merged, spec.yaml_key, value)
            else:
                delete_yaml_field(merged, spec.yaml_key)
        destination = checkout / yaml_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(dump_yaml_clean(merged), encoding="utf-8")
        touched_files.append(yaml_path)

    for comp_name, spec in file_specs:
        source_id = str(component_sources.get(comp_name, ancestor))
        ref = f"gen/{source_id}"
        blobs = git_tree_blobs(repo_root, ref, spec.path)
        target = checkout / spec.path
        if target.is_dir():
            for existing in sorted(target.rglob("*"), reverse=True):
                rel = existing.relative_to(checkout).as_posix()
                if existing.is_file() and rel not in blobs:
                    existing.unlink()
                elif existing.is_dir() and not any(existing.iterdir()):
                    existing.rmdir()
        elif target.is_file() and spec.path not in blobs:
            target.unlink()

        for rel_file, (mode, _sha) in blobs.items():
            content = git_show_bytes(repo_root, ref, rel_file)
            if content is None:
                raise RuntimeError(f"cannot read `{rel_file}` from git ref `{ref}` during GEPA merge")
            dest = checkout / rel_file
            if dest.is_dir():
                shutil.rmtree(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
            dest.chmod(0o755 if mode == "100755" else 0o644)
            touched_files.append(rel_file)

    return sorted(dict.fromkeys(touched_files))


def _generation_index(genid: str) -> str | None:
    match = re.match(r"(\d+)", str(genid).strip())
    return match.group(1) if match else None


def merge_plan_path(run_dir: Path, workspace: Path, genid: str) -> Path | None:
    direct = run_dir / "select" / "merge_plan.json"
    if direct.is_file():
        return direct
    gen_num = _generation_index(genid)
    if gen_num is not None:
        candidate = workspace / "runs" / f"gen-{gen_num}" / "select" / "merge_plan.json"
        if candidate.is_file():
            return candidate
    return None


def load_merge_plan(run_dir: Path, workspace: Path, genid: str) -> dict[str, Any] | None:
    path = merge_plan_path(run_dir, workspace, genid)
    if path is None:
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None
