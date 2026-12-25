"""Run an isolated Harbor editing agent and return its target artifact."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, SupportsFloat, SupportsIndex, cast
from urllib.parse import urlsplit

from evolve.agent import AgentCommandError, AgentRunResult
from evolve.config import load_config
from evolve.execution_runtime import execution_runtime_config, resolve_execution_runtime
from evolve.frozen.interfaces import OperatorContext
from evolve.git import git, head_commit, working_tree_changed_paths
from evolve.host_runtime import uv_executable, uv_run
from evolve.integrations.harbor._agent_roles import (
    effective_harbor_agent,
    is_candidate_miniswe_agent,
    is_installed_miniswe_agent,
    uses_miniswe_submission,
)
from evolve.integrations.harbor._runtime_plan import resolve_mounts
from evolve.mutate_budget import (
    harbor_mutate_budget,
    uses_harbor_per_attempt_timeout,
)
from evolve.patching import SurfacePolicy, load_surface_policy, patch_parent_ref
from evolve.runtime.uv import candidate_runtime_config, prepare_candidate_runtime
from evolve.surface import check_paths
from library._shared.artifacts import ensure_artifact_layout
from library._shared.trajectory import json_string_forms

_HARBOR_WORKDIR = "/app"
_ARTIFACT_SOURCE = "/app/task/workspace"
_READONLY_ARTIFACT_SOURCE = "/logs/artifacts"
_READONLY_REPORT = "ahe-debugger-response.md"
_EVAL_RECEIPT = ".evolve-eval-receipts.jsonl"
_SAFE_INLINE_INSTRUCTION_BYTES = 96 * 1024
_RETRY_EXCLUDE_EXCEPTIONS = (
    "VerifierTimeoutError",
    "RewardFileNotFoundError",
    "RewardFileEmptyError",
    "VerifierOutputParseError",
    "ApiUsageLimitError",
)
_VISIBLE_RUN_INPUTS = ("rollout", "analyze", "feedback")
_HIDDEN_WORKSPACE_ROOTS = {".git", ".venv", "runs", "artifacts", "archive.jsonl", _EVAL_RECEIPT, "evaluator"}
_EPHEMERAL_CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".hypothesis"})
_EPHEMERAL_CACHE_SUFFIXES = (".pyc", ".pyo")
_TASK_IDENTIFIER_CHARACTERS = rb"A-Za-z0-9_.-"
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b([a-z0-9_-]*(?:api[_-]?key|access[_-]?token|auth(?:orization)?|secret|password))\b"
    r"([\"']?)(\s*[:=]\s*)([^\s,;}]+)"
)
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_SENSITIVE_ENV_NAME = re.compile(r"(?i)(?:proxy|api[_-]?key|access[_-]?token|token|secret|password|authorization|auth)")
_CREDENTIAL_ENV = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_BASE")
_PROXY_ENV = (
    ("EVOLVE_HARBOR_HTTP_PROXY", "http_proxy", "HTTP_PROXY"),
    ("EVOLVE_HARBOR_HTTPS_PROXY", "https_proxy", "HTTPS_PROXY"),
)
_BYPASS_ENV = ("no_proxy", "NO_PROXY")


class _WorkspaceBundle:
    __slots__ = ("staging", "task_root", "workspace", "roots", "before")

    def __init__(
        self,
        staging: Path,
        task_root: Path,
        workspace: Path,
        roots: tuple[str, ...],
        before: dict[str, tuple[str, str]],
    ) -> None:
        self.staging = staging
        self.task_root = task_root
        self.workspace = workspace
        self.roots = roots
        self.before = before


def _validate_tree(root: Path) -> None:
    if not root.is_dir() or root.is_symlink():
        raise RuntimeError(f"editable root must be a real directory: {root}")
    for path in [root, *root.rglob("*")]:
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            raise RuntimeError(f"Harbor mutate runner does not accept symlinks: {path}")
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise RuntimeError(f"Harbor mutate runner does not accept special files: {path}")


def _editable_roots(value: object, surface: SurfacePolicy) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError("editable_roots must contain at least one root")
    roots: list[str] = []
    for raw in value:
        if not isinstance(raw, str) or not raw or Path(raw).name != raw or raw in (".", ".."):
            raise ValueError(f"editable root must be one top-level relative directory: {raw!r}")
        if raw in roots:
            raise ValueError(f"duplicate editable root: {raw}")
        includes = surface.include or ["target/**"]
        root_is_mutable = not check_paths([raw], surface.include, surface.exclude)
        contains_mutable_path = any(pattern.startswith(raw + "/") for pattern in includes)
        if not root_is_mutable and not contains_mutable_path:
            raise ValueError(f"editable root contains no mutable surface paths: {raw}")
        roots.append(raw)
    return tuple(roots)


def _copy_tree(source: Path, destination: Path, *, ignore=None) -> None:
    if not source.exists():
        return
    if source.is_dir() and not source.is_symlink():
        shutil.copytree(source, destination, symlinks=True, dirs_exist_ok=True, ignore=ignore)
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination, follow_symlinks=False)


def _ignored_checkout_paths(checkout: Path) -> set[str]:
    result = git(
        checkout,
        "ls-files",
        "--others",
        "--ignored",
        "--exclude-standard",
        "--directory",
        "-z",
    )
    return {path.rstrip("/") for path in result.stdout.split("\0") if path}


def _is_ephemeral_cache_path(relative: Path) -> bool:
    if not relative.parts:
        return False
    if any(part in _EPHEMERAL_CACHE_DIRS for part in relative.parts):
        return True
    name = relative.name
    return name.endswith(_EPHEMERAL_CACHE_SUFFIXES) or name == ".coverage" or name.startswith(".coverage.")


def _checkout_copy_ignore(checkout: Path, ignored: set[str]):
    root = checkout.resolve()

    def ignore(directory: str, names: list[str]) -> set[str]:
        relative = Path(directory).resolve().relative_to(root)
        return {
            name
            for name in names
            if (relative / name).as_posix() in ignored or _is_ephemeral_cache_path(relative / name)
        }

    return ignore


def _copy_checkout_inputs(checkout: Path, workspace: Path, excluded_roots: set[str]) -> None:
    ignored = _ignored_checkout_paths(checkout)
    ignore = _checkout_copy_ignore(checkout, ignored)
    for source in checkout.iterdir():
        relative = source.relative_to(checkout).as_posix()
        if (
            source.name not in excluded_roots
            and relative not in ignored
            and not _is_ephemeral_cache_path(Path(source.name))
        ):
            _copy_tree(source, workspace / source.name, ignore=ignore)


def _runs_ignore(runs_root: Path):
    resolved_root = runs_root.resolve()

    def ignore(directory: str, names: list[str]) -> set[str]:
        current = Path(directory).resolve()
        ignored: set[str] = set()
        if current == resolved_root:
            ignored.add("worktrees")
        try:
            relative = current.relative_to(resolved_root)
        except ValueError:
            return ignored
        if len(relative.parts) >= 3 and relative.parts[-2:] == ("mutate", "harbor"):
            ignored.update({"jobs", "tasks"})
        return ignored.intersection(names)

    return ignore


def _manifest_ignored(relative: Path) -> bool:
    if not relative.parts:
        return False
    return (
        relative.parts[0] in {".git", ".venv", "runs", "artifacts"}
        or relative.as_posix() in {"archive.jsonl", _EVAL_RECEIPT}
        or _is_ephemeral_cache_path(relative)
    )


def _tree_manifest(root: Path) -> dict[str, tuple[str, str]]:
    manifest: dict[str, tuple[str, str]] = {}
    for directory, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(directory)
        relative_dir = current.relative_to(root)
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            path = current / name
            relative = relative_dir / name
            if _manifest_ignored(relative):
                continue
            if path.is_symlink():
                manifest[relative.as_posix()] = ("symlink", os.readlink(path))
            else:
                manifest[relative.as_posix()] = ("directory", "")
                kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            path = current / name
            relative = relative_dir / name
            if _manifest_ignored(relative):
                continue
            key = relative.as_posix()
            if path.is_symlink():
                manifest[key] = ("symlink", os.readlink(path))
            elif path.is_file():
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                manifest[key] = ("file", digest)
            else:
                manifest[key] = ("special", "")
    return manifest


def _git_ignored(checkout: Path, relative: Path, *, directory: bool = False) -> bool:
    candidates = [relative.as_posix()]
    if directory:
        candidates.append(relative.as_posix() + "/")
    return any(
        git(checkout, "check-ignore", "--quiet", "--", candidate, check=False).returncode == 0
        for candidate in candidates
    )


def _nonignored_manifest_changes(
    checkout: Path,
    paths: list[str],
    before: dict[str, tuple[str, str]],
    after: dict[str, tuple[str, str]],
) -> list[str]:
    ignored_directories: list[str] = []
    visible: list[str] = []
    for path in sorted(paths, key=lambda item: (len(Path(item).parts), item)):
        if any(path == root or path.startswith(root + "/") for root in ignored_directories):
            continue
        kind = (after.get(path) or before.get(path) or ("", ""))[0]
        if _git_ignored(checkout, Path(path), directory=kind == "directory"):
            if kind == "directory":
                ignored_directories.append(path)
            continue
        visible.append(path)
    return sorted(visible)


def _initialize_sanitized_git(workspace: Path) -> None:
    git(workspace, "init", "--quiet")
    git(workspace, "config", "user.name", "RSIHub Mutate Operator")
    git(workspace, "config", "user.email", "mutate@rsihub.invalid")
    # This repository is copied into the Harbor task immediately after the
    # baseline commit.  Git may otherwise detach automatic maintenance on
    # platforms such as macOS, racing that copy as maintenance.lock appears
    # and disappears underneath shutil/tar.
    git(workspace, "config", "maintenance.auto", "false")
    git(workspace, "config", "gc.auto", "0")
    git(workspace, "add", "--all")
    git(workspace, "commit", "--quiet", "--no-gpg-sign", "-m", "sanitized mutate baseline")


def _copy_visible_generation_inputs(source: Path, destination: Path) -> None:
    for name in _VISIBLE_RUN_INPUTS:
        subtree = source / name
        if subtree.exists():
            copied = destination / name
            # trajectory_only uses isolated Harbor jobs to produce the
            # published evidence bundle. Those jobs are implementation
            # artifacts, not mutate evidence, and may contain the judge
            # model's unrelated context (including names that overlap private
            # task partitions). Only the analyzer's published outputs belong
            # in the editing bundle.
            ignore = shutil.ignore_patterns("judge") if name == "analyze" else None
            _copy_tree(subtree, copied, ignore=ignore)
            # Certified replay snapshots are intentionally frozen in the
            # experiment workspace. Docker Compose's artifact copier preserves
            # those directory modes, then cannot create their descendants in
            # the host destination. The mutate bundle is disposable and
            # changes under runs/ are never imported, so keep the files intact
            # while allowing the bundle itself to round-trip as an artifact.
            for current, _, _ in os.walk(copied, followlinks=False):
                directory = Path(current)
                directory.chmod(stat.S_IMODE(directory.stat().st_mode) | stat.S_IWUSR)


def _hidden_siblings(ctx: OperatorContext) -> set[str]:
    if "-" not in ctx.genid or not load_config(ctx.workspace / "evolve.yaml")["experiment"].get(
        "shared_parent_evidence"
    ):
        return set()
    generation = ctx.genid.split("-", 1)[0]
    return {f"{generation}-{index}" for index in range(ctx.fan_out)} - {ctx.genid}


def _copy_visible_run_inputs(ctx: OperatorContext, workspace: Path) -> None:
    runs = ctx.workspace / "runs"
    copied_sources: set[Path] = set()
    hidden = _hidden_siblings(ctx)
    if runs.is_dir():
        for generation in sorted(runs.glob("gen-*")):
            if generation.name.removeprefix("gen-") in hidden:
                continue
            if generation.is_dir() and not generation.is_symlink():
                _copy_visible_generation_inputs(
                    generation,
                    workspace / "runs" / generation.name,
                )
                copied_sources.add(generation.resolve())
    if ctx.run_dir.resolve() not in copied_sources:
        _copy_visible_generation_inputs(
            ctx.run_dir,
            workspace / "runs" / f"gen-{ctx.genid}",
        )


def _private_task_names(workspace: Path, splits: tuple[str, ...] = ("gate", "sealed")) -> tuple[str, ...]:
    path = workspace / "evaluator" / "splits.json"
    if not path.exists():
        return ()
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Unreadable evaluator/splits.json for private split protection: {path}") from exc
    tasks = payload.get("tasks") if isinstance(payload, dict) else None
    if not isinstance(tasks, dict):
        raise RuntimeError(f"Malformed evaluator/splits.json missing `tasks` mapping: {path}")
    if "gate" not in tasks:
        raise RuntimeError(f"Malformed evaluator/splits.json missing required `gate` split: {path}")
    names: set[str] = set()
    for split in splits:
        if split not in tasks:
            continue
        values = tasks.get(split)
        if not isinstance(values, list) or any(not isinstance(item, str) or not item.strip() for item in values):
            raise RuntimeError(f"Malformed evaluator/splits.json `{split}` split list: {path}")
        names.update(name.strip() for name in values)
    return tuple(sorted(names))


def _check_bundle_file(
    path: Path,
    pattern: re.Pattern[bytes] | None,
    overlap: int,
    secrets: tuple[bytes, ...],
) -> None:
    # Include boundary context across chunks, including for JSON-escaped tokens.
    tail = b""
    start = 0
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            content = tail + chunk
            if any(secret in content for secret in secrets):
                raise RuntimeError("Harbor mutate workspace contains a sensitive token")
            if pattern is not None:
                # The first byte of a truncated tail is lookbehind context,
                # not a new identifier boundary.
                match = pattern.search(content, start)
                if match is not None and (not chunk or match.end() < len(content)):
                    raise RuntimeError("Harbor mutate workspace contains a private gate/sealed task identifier")
            if not chunk:
                break
            start = int(len(content) > overlap)
            tail = content[-overlap:]


def _private_task_base_pattern(private_names: tuple[str, ...]) -> re.Pattern[bytes] | None:
    if not private_names:
        return None
    encoded_names = tuple(name.encode() for name in sorted(private_names, key=len, reverse=True))
    return re.compile(
        rb"(?<![A-Za-z0-9-])(?:" + rb"|".join(re.escape(name) for name in encoded_names) + rb")(?![A-Za-z0-9-])"
    )


def _private_task_pattern(private_names: tuple[str, ...]) -> re.Pattern[bytes] | None:
    if not private_names:
        return None
    encoded_names = tuple(name.encode() for name in sorted(private_names, key=len, reverse=True))
    return re.compile(
        rb"(?<![A-Za-z0-9-])(?:"
        + rb"|".join(re.escape(name) for name in encoded_names)
        + rb")(?:__[A-Za-z0-9_.-]+)?(?![A-Za-z0-9-])"
    )


_SENSITIVE_BUNDLE_ENV_RE = re.compile(r"(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH)", re.IGNORECASE)


def _bundle_secrets(config: Mapping[str, Any] | None = None) -> tuple[bytes, ...]:
    configured = (config or {}).get("agent_env")
    environments = [os.environ]
    if isinstance(configured, dict):
        environments.append(configured)
    forms = {
        form.encode("utf-8", errors="surrogateescape")
        for env in environments
        for key, value in env.items()
        if _SENSITIVE_BUNDLE_ENV_RE.search(str(key)) and isinstance(value, str) and len(value) >= 8
        for form in json_string_forms(value)
    }
    return tuple(sorted(forms, key=len, reverse=True))


def _redact_private_tasks_from_run_inputs(
    workspace: Path,
    private_names: tuple[str, ...],
    *,
    secrets: tuple[bytes, ...] | None = None,
) -> None:
    """Sanitize only disposable copies of evidence, including filenames and directory names."""
    pattern = _private_task_pattern(private_names)
    base_pat = _private_task_base_pattern(private_names)
    if secrets is None:
        secrets = _bundle_secrets()
    if pattern is None and not secrets:
        return
    for name in ("runs", "artifacts", "training-evidence.json"):
        root = workspace / name
        if root.is_symlink():
            raise RuntimeError("Unexpected link in copied Harbor evidence")
        if not root.exists():
            continue
        paths = sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True) if root.is_dir() else [root]
        for path in paths:
            if path.is_symlink():
                raise RuntimeError("Unexpected link in copied Harbor evidence")
            if path.is_file():
                content = path.read_bytes()
                redacted = content
                for secret in secrets:
                    redacted = redacted.replace(secret, b"[REDACTED]")
                if pattern is not None:
                    redacted = pattern.sub(b"[PRIVATE_TASK]", redacted)
                if redacted != content:
                    path.write_bytes(redacted)
            if path == root:
                continue
            raw_name = os.fsencode(path.name)
            clean = raw_name
            for secret in secrets:
                clean = clean.replace(secret, b"REDACTED")
            if base_pat is not None:
                clean = base_pat.sub(b"REDACTED_PRIVATE_TASK", clean)
            if clean != raw_name:
                clean_stem = os.fsdecode(clean)
                target_p = path.with_name(clean_stem)
                idx_dup = 1
                while target_p.exists() or target_p.is_symlink():
                    target_p = path.with_name(f"{idx_dup}_{clean_stem}")
                    idx_dup += 1
                path.rename(target_p)


def _assert_private_tasks_absent(
    workspace: Path,
    prompt: str,
    private_names: tuple[str, ...],
    *,
    secrets: tuple[bytes, ...] | None = None,
) -> None:
    base_pattern = _private_task_base_pattern(private_names)
    if secrets is None:
        secrets = _bundle_secrets()
    if base_pattern is None and not secrets:
        return
    instruction = prompt.encode()
    if any(secret in instruction for secret in secrets):
        raise RuntimeError("Harbor mutate prompt contains a sensitive token")
    if base_pattern is not None and base_pattern.search(instruction):
        raise RuntimeError("Harbor mutate prompt contains a private gate/sealed task identifier")
    overlap = max(
        max((len(name.encode()) for name in private_names), default=0) + 2,
        max(map(len, secrets), default=0),
    )
    for path in workspace.rglob("*"):
        if ".git" in path.relative_to(workspace).parts:
            continue
        name = os.fsencode(path.name)
        if any(secret in name for secret in secrets):
            raise RuntimeError("Harbor mutate workspace path contains a sensitive token")
        if base_pattern is not None and base_pattern.search(name):
            raise RuntimeError("Harbor mutate workspace path contains a private gate/sealed task identifier")
        if path.is_file():
            _check_bundle_file(path, base_pattern, overlap, secrets)


def _expose_gate_data(config: dict[str, Any]) -> bool:
    value = config.get("expose_gate_data", False)
    if not isinstance(value, bool):
        raise ValueError("expose_gate_data must be true or false")
    return value


def _copy_full_workspace_inputs(checkout: Path, ctx: OperatorContext, workspace: Path) -> None:
    for path in workspace.iterdir():
        if path.name != ".git":
            _remove(path)
    _copy_checkout_inputs(
        checkout,
        workspace,
        {".git", "runs", "archive.jsonl", _EVAL_RECEIPT},
    )
    archive = ctx.workspace / "archive.jsonl"
    if archive.is_file():
        _copy_tree(archive, workspace / "archive.jsonl")
    receipt = ctx.workspace / _EVAL_RECEIPT
    if receipt.is_file():
        _copy_tree(receipt, workspace / _EVAL_RECEIPT)
    runs = ctx.workspace / "runs"
    if runs.is_dir():
        _copy_tree(runs, workspace / "runs", ignore=_runs_ignore(runs))
    if ctx.run_dir.is_dir():
        _copy_tree(
            ctx.run_dir,
            workspace / "runs" / f"gen-{ctx.genid}",
            ignore=_runs_ignore(ctx.run_dir.parent),
        )


def _copy_artifact_inputs(ctx: OperatorContext, workspace: Path) -> None:
    ensure_artifact_layout(ctx.workspace, ctx.genid)
    artifacts = ctx.workspace / "artifacts"
    if artifacts.exists():
        _validate_tree(artifacts)
        hidden = _hidden_siblings(ctx)

        def skip_siblings(directory, names):
            return hidden.intersection(names) if Path(directory) == artifacts / "generations" else set()

        _copy_tree(artifacts, workspace / "artifacts", ignore=skip_siblings)
    (workspace / "artifacts" / "user").mkdir(parents=True, exist_ok=True)
    (workspace / "artifacts" / "generations" / ctx.genid).mkdir(parents=True, exist_ok=True)


def _prepare_bundle(
    checkout: Path,
    ctx: OperatorContext,
    value: object,
    surface: SurfacePolicy,
    *,
    prompt: str = "",
    evidence_packet: str | None = None,
) -> _WorkspaceBundle:
    roots = _editable_roots(value, surface)
    for root in roots:
        _validate_tree(checkout / root)
    staging = Path(tempfile.mkdtemp(prefix="evolve-harbor-", dir=checkout.parent))
    task_root = staging / "task"
    workspace = task_root / "workspace"
    try:
        task_root.mkdir(parents=True)
        expose_gate_data = _expose_gate_data(ctx.config)
        if expose_gate_data and _private_task_names(ctx.workspace, ("sealed",)):
            raise RuntimeError("expose_gate_data cannot be enabled when the sealed split is non-empty")
        if evidence_packet is not None:
            if expose_gate_data:
                raise ValueError("an isolated evidence packet requires expose_gate_data=false")
            workspace.mkdir()
            ignore = _checkout_copy_ignore(checkout, _ignored_checkout_paths(checkout))
            for root in roots:
                _copy_tree(checkout / root, workspace / root, ignore=ignore)
            (workspace / "training-evidence.json").write_text(evidence_packet)
        elif expose_gate_data:
            git(checkout, "clone", "--quiet", "--no-hardlinks", str(checkout), str(workspace))
            git(workspace, "checkout", "--quiet", "--detach", head_commit(checkout))
            _copy_full_workspace_inputs(checkout, ctx, workspace)
        else:
            workspace.mkdir()
            _copy_checkout_inputs(checkout, workspace, _HIDDEN_WORKSPACE_ROOTS)
            _copy_visible_run_inputs(ctx, workspace)
        if evidence_packet is None:
            _copy_artifact_inputs(ctx, workspace)
        private_names = () if expose_gate_data else _private_task_names(ctx.workspace)
        secrets = _bundle_secrets(ctx.config)
        _redact_private_tasks_from_run_inputs(workspace, private_names, secrets=secrets)
        _assert_private_tasks_absent(workspace, prompt, private_names, secrets=secrets)
        if not expose_gate_data:
            _initialize_sanitized_git(workspace)
        return _WorkspaceBundle(staging, task_root, workspace, roots, _tree_manifest(workspace))
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def _copy_returned_tree(checkout: Path, source: Path, destination: Path, relative: Path) -> None:
    if not source.is_dir() or source.is_symlink():
        raise RuntimeError(f"returned candidate root must be a real directory: {source}")
    destination.mkdir()
    for child in source.iterdir():
        child_relative = relative / child.name
        mode = child.lstat().st_mode
        if _is_ephemeral_cache_path(child_relative) or _git_ignored(
            checkout, child_relative, directory=stat.S_ISDIR(mode)
        ):
            continue
        if stat.S_ISLNK(mode):
            raise RuntimeError(f"Harbor mutate runner does not accept symlinks: {child}")
        if stat.S_ISDIR(mode):
            _copy_returned_tree(checkout, child, destination / child.name, child_relative)
        elif stat.S_ISREG(mode):
            shutil.copy2(child, destination / child.name)
        else:
            raise RuntimeError(f"Harbor mutate runner does not accept special files: {child}")


def _copy_regular_tree(source: Path, destination: Path) -> None:
    """Copy only regular files/directories, treating a deleted namespace as empty."""
    if source.is_symlink():
        raise RuntimeError(f"Harbor mutate runner does not accept symlinks: {source}")
    if not source.exists():
        destination.mkdir(parents=True)
        return
    if not source.is_dir():
        raise RuntimeError(f"returned artifact namespace must be a real directory: {source}")
    destination.mkdir(parents=True)
    for child in source.iterdir():
        mode = child.lstat().st_mode
        if stat.S_ISLNK(mode):
            raise RuntimeError(f"Harbor mutate runner does not accept symlinks: {child}")
        if stat.S_ISDIR(mode):
            _copy_regular_tree(child, destination / child.name)
        elif stat.S_ISREG(mode):
            shutil.copy2(child, destination / child.name)
        else:
            raise RuntimeError(f"Harbor mutate runner does not accept special files: {child}")


def _install_bundle(
    checkout: Path,
    returned: Path,
    bundle: _WorkspaceBundle,
    parent_ref: str,
    surface: SurfacePolicy,
    *,
    artifact_workspace: Path | None = None,
    genid: str | None = None,
) -> list[str]:
    if not returned.is_dir() or returned.is_symlink():
        raise RuntimeError("returned workspace must be a real directory")
    returned_artifacts = returned / "artifacts"
    if returned_artifacts.exists() or returned_artifacts.is_symlink():
        _validate_tree(returned_artifacts)
    after = _tree_manifest(returned)
    changed_workspace = [path for path in set(bundle.before) | set(after) if bundle.before.get(path) != after.get(path)]
    changed_workspace = _nonignored_manifest_changes(checkout, changed_workspace, bundle.before, after)
    violations = check_paths(changed_workspace, surface.include, surface.exclude)
    if violations:
        raise RuntimeError("returned workspace mutated paths outside surface: " + ", ".join(violations))

    transaction = bundle.staging / "install"
    replacements = transaction / "replacements"
    backups = transaction / "backups"
    replacements.mkdir(parents=True)
    backups.mkdir()
    moved: list[str] = []
    installed: list[str] = []
    artifact_destination: Path | None = None
    artifact_backup = backups / "artifact-generation"
    artifact_installed = False
    artifact_moved = False
    try:
        for root in bundle.roots:
            _copy_returned_tree(checkout, returned / root, replacements / root, Path(root))
        if artifact_workspace is not None and genid is not None:
            if not genid or genid in {".", ".."} or "/" in genid or "\\" in genid:
                raise ValueError(f"invalid generation id for artifact path: {genid!r}")
            artifact_relative = Path("artifacts") / "generations" / genid
            artifact_destination = artifact_workspace / artifact_relative
            _copy_regular_tree(returned / artifact_relative, replacements / "artifact-generation")
        for root in bundle.roots:
            (checkout / root).rename(backups / root)
            moved.append(root)
            (replacements / root).rename(checkout / root)
            installed.append(root)
        if artifact_destination is not None:
            artifact_destination.parent.mkdir(parents=True, exist_ok=True)
            if artifact_destination.exists():
                artifact_destination.rename(artifact_backup)
                artifact_moved = True
            (replacements / "artifact-generation").rename(artifact_destination)
            artifact_installed = True

        changed = [
            path
            for path in working_tree_changed_paths(checkout, parent_ref)
            if any(path == root or path.startswith(root + "/") for root in bundle.roots)
        ]
        violations = check_paths(changed, surface.include, surface.exclude)
        if violations:
            raise RuntimeError("returned workspace mutated paths outside surface: " + ", ".join(violations))
        diff = git(checkout, "diff", "--check", parent_ref, "--", *bundle.roots, check=False)
        if diff.returncode:
            raise RuntimeError(f"returned workspace failed git diff --check: {(diff.stderr or diff.stdout).strip()}")
        shutil.rmtree(transaction)
        return changed
    except Exception:
        if artifact_installed and artifact_destination is not None:
            _remove(artifact_destination)
        if artifact_moved and artifact_destination is not None:
            artifact_backup.rename(artifact_destination)
        for root in reversed(installed):
            _remove(checkout / root)
        for root in reversed(moved):
            _remove(checkout / root)
            (backups / root).rename(checkout / root)
        shutil.rmtree(transaction, ignore_errors=True)
        raise


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    path.chmod(0o600)


def _instruction_transport(agent: str, prompt_path: Path, *, use_evolved_agent: bool = False) -> dict[str, object]:
    size = prompt_path.stat().st_size
    safe = is_installed_miniswe_agent(agent) or (use_evolved_agent and is_candidate_miniswe_agent(agent))
    mode = "mounted-file" if safe else "inline-argument"
    if size > _SAFE_INLINE_INSTRUCTION_BYTES and not safe:
        raise RuntimeError(
            f"harbor_instruction_transport_unsafe: agent={agent} bytes={size} limit={_SAFE_INLINE_INSTRUCTION_BYTES}"
        )
    return {"bytes": size, "mode": mode, "safe": safe}


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _redact(text: str, environment: Mapping[str, str] | None = None) -> str:
    configured = os.environ if environment is None else environment
    values = {value for name, value in configured.items() if _SENSITIVE_ENV_NAME.search(name) and len(value) >= 8}
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, "[REDACTED]")
    text = _BEARER.sub("Bearer [REDACTED]", text)
    return _SECRET_ASSIGNMENT.sub(lambda match: f"{match.group(1)}{match.group(2)}{match.group(3)}[REDACTED]", text)


def _redaction_environment(config: dict[str, Any]) -> dict[str, str]:
    return {**os.environ, **_agent_env(config)}


def _nonnegative_int(value: object, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _positive_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(cast(str | SupportsFloat | SupportsIndex, value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _retry_config(config: dict[str, Any]) -> dict[str, Any]:
    max_retries = _nonnegative_int(config.get("max_retries"), 0)
    retry: dict[str, Any] = {"max_retries": max_retries}
    if max_retries:
        retry["exclude_exceptions"] = list(_RETRY_EXCLUDE_EXCEPTIONS)
    return retry


def _mutate_process_timeout_s(config: dict[str, Any], timeout_s: float) -> float | None:
    if not uses_harbor_per_attempt_timeout(config):
        return None
    max_retries = _nonnegative_int(config.get("max_retries"), 0)
    return harbor_mutate_budget(timeout_s, max_retries).harbor_process_s


def _append_agent_env(command: list[str], config: dict[str, Any]) -> None:
    for key, value in _agent_env(config).items():
        command.extend(["--ae", f"{key}={value}"])


def _agent_env(config: dict[str, Any]) -> dict[str, str]:
    values: dict[str, str] = {}
    agent = effective_harbor_agent(config, default="").strip().lower()
    for override, lower, upper in _PROXY_ENV:
        value = os.environ.get(override) or os.environ.get(lower) or os.environ.get(upper)
        if value:
            values.update({lower: value, upper: value})
    for name in _BYPASS_ENV:
        value = os.environ.get(name)
        if value:
            values[name] = value
    bypass_override = os.environ.get("EVOLVE_HARBOR_NO_PROXY")
    if bypass_override:
        values.update({name: bypass_override for name in _BYPASS_ENV})
    # Harbor's Codex agent mounts the host Codex home, including auth.json.
    # Do not let evaluator/judge endpoints exported by the driver override
    # that login. A custom Codex provider remains available through an
    # explicit mutate.agent_env mapping.
    if agent != "codex":
        for name in _CREDENTIAL_ENV:
            value = os.environ.get(name)
            if value:
                values[name] = value
    configured = config.get("agent_env")
    if isinstance(configured, dict):
        values.update({str(key): str(value) for key, value in configured.items()})
    if values.get("OPENAI_BASE_URL"):
        values.pop("OPENAI_API_BASE", None)
    for _, lower, upper in _PROXY_ENV:
        value = values.get(lower) or values.get(upper)
        if value:
            values.update({lower: value, upper: value})
    base_url = values.get("OPENAI_BASE_URL") or values.get("OPENAI_API_BASE")
    bypass_entries: list[str] = []
    for name in _BYPASS_ENV:
        for entry in values.get(name, "").split(","):
            entry = entry.strip()
            if entry and entry not in bypass_entries:
                bypass_entries.append(entry)
    if base_url:
        hostname = urlsplit(base_url).hostname
        if not hostname:
            raise ValueError("configured model base URL has no hostname")
        if hostname not in bypass_entries:
            bypass_entries.append(hostname)
    if bypass_entries:
        bypass = ",".join(bypass_entries)
        values.update({name: bypass for name in _BYPASS_ENV})
    if agent == "codex":
        # Harbor redacts literal values for environment keys containing
        # "AUTH" when it persists a job. Keep this as a resolvable template
        # so the trial receives a boolean value instead of "****".
        values["CODEX_FORCE_AUTH_JSON"] = "${CODEX_FORCE_AUTH_JSON:-1}"
    force_auth = os.environ.get("CODEX_FORCE_AUTH_JSON")
    if force_auth and "CODEX_FORCE_AUTH_JSON" not in values:
        values["CODEX_FORCE_AUTH_JSON"] = force_auth
    return values


def _harbor_process_env(
    config: dict[str, Any], values: dict[str, str], *, workspace: Path | None = None
) -> dict[str, str]:
    sanitized = dict(values)
    if effective_harbor_agent(config, default="").strip().lower() == "codex":
        for name in _CREDENTIAL_ENV:
            sanitized.pop(name, None)
    runtime_values = load_config(workspace / "evolve.yaml")["execution_runtime"] if workspace is not None else {}
    runtime = resolve_execution_runtime(execution_runtime_config(runtime_values), sanitized)
    return runtime.process_environment(sanitized)


def _normalize_exec_mounts(mounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{key: value for key, value in mount.items() if key != "read_only" or value is True} for mount in mounts]


def _ensure_candidate_runtime_warm(checkout: Path, workspace: Path) -> None:
    evaluator = load_config(checkout / "evolve.yaml").get("evaluator", {})
    evaluator_map = evaluator if isinstance(evaluator, dict) else {}
    runtime = candidate_runtime_config(checkout, evaluator_map)
    if runtime is None:
        return
    runtime_root = workspace / "runs" / "runtime"
    uv_cache = Path(os.environ.get("EVOLVE_UV_CACHE_DIR") or runtime_root / "uv-cache").expanduser().resolve()
    uv_python = (
        Path(os.environ.get("EVOLVE_UV_PYTHON_INSTALL_DIR") or runtime_root / "uv-python").expanduser().resolve()
    )
    if uv_cache.is_dir() and any(uv_cache.iterdir()) and uv_python.is_dir() and any(uv_python.iterdir()):
        return
    runtime_root.mkdir(parents=True, exist_ok=True)
    lock_path = runtime_root / ".candidate-runtime.lock"
    with lock_path.open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if uv_cache.is_dir() and any(uv_cache.iterdir()) and uv_python.is_dir() and any(uv_python.iterdir()):
            return
        with tempfile.TemporaryDirectory(prefix="meta-runtime-", dir=runtime_root) as tmp_dir:
            prepared = prepare_candidate_runtime(
                checkout,
                Path(tmp_dir),
                runtime_root,
                head_commit(checkout),
                evaluator_map,
            )
            if not prepared.ready:
                raise RuntimeError(f"candidate runtime preparation failed: {prepared.reason}")


EDITABLE_MUTATE_AGENT_SOURCE_ENV = "EVOLVE_EDITABLE_MUTATE_AGENT_SOURCE"


def resolve_editable_mutate_agent_source(checkout: Path, config: Mapping[str, Any]) -> str | None:
    """Resolve an optional checkout-relative editable mutate agent source directory."""
    raw = config.get("editable_mutate_agent_source")
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("editable_mutate_agent_source must be a string")
    value = raw.strip()
    if not value:
        return None
    root = checkout.resolve()
    if value == "auto":
        default_meta = checkout / "operators" / "mutate_agent"
        if default_meta.is_dir() and not default_meta.is_symlink():
            return "operators/mutate_agent"
        if (checkout / "target" / "src" / "minisweagent").is_dir() or (checkout / "target" / "minisweagent").is_dir():
            return "target"
        return None
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"editable_mutate_agent_source must be checkout-relative: {value}")
    resolved = (checkout / relative).resolve()
    if root not in resolved.parents:
        raise ValueError(f"editable_mutate_agent_source escaped the checkout: {value}")
    if not resolved.is_dir() or resolved.is_symlink():
        raise ValueError(f"editable_mutate_agent_source directory does not exist: {relative.as_posix()}")
    return relative.as_posix()


def _candidate_miniswe_exec_inputs(
    checkout: Path,
    workspace: Path | None,
    config: dict[str, Any],
    agent_env: dict[str, str],
    *,
    source_relative: str | None = None,
) -> tuple[dict[str, str], list[dict[str, Any]], list[str]]:
    if workspace is not None:
        _ensure_candidate_runtime_warm(checkout, workspace)
    evaluator = load_config(checkout / "evolve.yaml").get("evaluator", {})
    runtime = candidate_runtime_config(checkout, evaluator if isinstance(evaluator, dict) else {})
    default_cache = (
        workspace / "runs" / "runtime" / "uv-cache" if workspace is not None else Path.home() / ".evolve" / "uv-cache"
    )
    uv_cache = Path(os.environ.get("EVOLVE_UV_CACHE_DIR") or default_cache).expanduser().resolve()
    mount_env = dict(os.environ)
    if runtime is not None and workspace is not None and not mount_env.get("EVOLVE_CANDIDATE_RUNTIME_MOUNTS_JSON"):
        mount_env.setdefault(
            "EVOLVE_UV_PYTHON_INSTALL_DIR",
            str((workspace / "runs" / "runtime" / "uv-python").resolve()),
        )
    mounts = _normalize_exec_mounts(resolve_mounts(mount_env, uv_cache))
    python_mount_target = next(
        (
            str(mount["target"])
            for mount in mounts
            if mount.get("target") in {"/opt/evolve/uv/python", "/installed-agent/uv-python"}
        ),
        None,
    )
    env = dict(agent_env)
    candidate_source = (checkout / (source_relative or "target")).resolve()
    env["EVOLVE_CANDIDATE_SOURCE"] = str(candidate_source)
    env.setdefault("EVOLVE_UV_BINARY", uv_executable())
    env.setdefault("UV_CACHE_DIR", "/opt/evolve/uv/cache")
    env.setdefault("UV_LINK_MODE", "copy")
    env.setdefault("UV_OFFLINE", "1")
    if python_mount_target:
        env.setdefault("UV_PYTHON_INSTALL_DIR", python_mount_target)
    if runtime is not None:
        env.setdefault("UV_PYTHON", str(runtime.python))
    kwargs = config.get("agent_kwargs")
    if isinstance(kwargs, dict):
        if kwargs.get("reasoning_effort") is not None:
            env.setdefault("MINISWE_REASONING_EFFORT", str(kwargs["reasoning_effort"]))
        if kwargs.get("cost_limit") is not None:
            env.setdefault("MINISWE_COST_LIMIT", str(kwargs["cost_limit"]))
        if kwargs.get("step_limit") is not None:
            env.setdefault("MINISWE_STEP_LIMIT", str(kwargs["step_limit"]))
    overlays_raw = os.environ.get("EVOLVE_HARBOR_EXTRA_DOCKER_COMPOSE_JSON", "[]")
    overlays = json.loads(overlays_raw)
    compose = [str(Path(path).resolve()) for path in overlays] if isinstance(overlays, list) else []
    return env, mounts, compose


def _installed_miniswe_config_command(
    harbor: list[str],
    source: Path,
    prompt_path: Path,
    jobs_root: Path,
    tasks_dir: Path,
    job_name: str,
    config: dict[str, Any],
    *,
    artifact: str | None,
    agent_timeout_s: float | None,
    checkout: Path | None = None,
    workspace: Path | None = None,
) -> list[str]:
    agent_name = effective_harbor_agent(config)
    agent_env = _agent_env(config)
    editable_rel = resolve_editable_mutate_agent_source(checkout, config) if checkout is not None else None
    if editable_rel:
        agent_env[EDITABLE_MUTATE_AGENT_SOURCE_ENV] = f"/app/task/workspace/{editable_rel}"
    mounts: list[dict[str, Any]] = []
    compose_overlays: list[str] = []
    if is_candidate_miniswe_agent(agent_name):
        if checkout is None:
            raise ValueError("candidate MiniSWE execution requires a checkout path")
        agent_env, mounts, compose_overlays = _candidate_miniswe_exec_inputs(
            checkout,
            workspace,
            config,
            agent_env,
            source_relative=editable_rel,
        )
    agent: dict[str, Any] = {
        "name": agent_name,
        "env": agent_env,
    }
    if agent_timeout_s is not None:
        agent["override_timeout_sec"] = agent_timeout_s
    model = config.get("model")
    if model:
        agent["model_name"] = str(model)
    kwargs = config.get("agent_kwargs")
    if isinstance(kwargs, dict) and kwargs:
        excluded_kwargs = {"version"} if is_candidate_miniswe_agent(agent_name) else set()
        filtered_kwargs = {str(key): value for key, value in kwargs.items() if str(key) not in excluded_kwargs}
        if filtered_kwargs:
            agent["kwargs"] = filtered_kwargs

    compile_environment: dict[str, Any] = {"paths": [str(source.resolve())]}
    image = config.get("image")
    if image:
        compile_environment["docker_image"] = str(image)
    workdir = str(config.get("workdir") or "/app")
    if workdir != "/app":
        compile_environment["workdir"] = workdir
    compile_config: dict[str, Any] = {
        "task_name_prefix": job_name,
        "output_dir": str(tasks_dir.resolve()),
        "instructions": [{"text": prompt_path.read_text()}],
        "artifacts": [artifact] if artifact else [],
        "environments": [compile_environment],
        "verifiers": ([{"auto_verifier": {"required_artifacts": [artifact]}}] if artifact else []),
    }
    environment: dict[str, Any] = {"type": str(config.get("environment") or "docker")}
    environment_kwargs = config.get("environment_kwargs")
    if isinstance(environment_kwargs, dict):
        environment["kwargs"] = environment_kwargs
    if mounts:
        environment["mounts"] = mounts
    if compose_overlays:
        environment["extra_docker_compose"] = compose_overlays
    job_config: dict[str, Any] = {
        "job_name": job_name,
        "jobs_dir": str(jobs_root.resolve()),
        "n_concurrent_trials": 1,
        "quiet": os.environ.get("EVOLVE_LIVE_OUTPUT") != "1",
        "retry": _retry_config(config),
        "environment": environment,
        "agents": [agent],
    }
    if not artifact:
        job_config["verifier"] = {"disable": True}
    exec_config = {"map": {"compile": compile_config, "job": job_config}}
    config_path = prompt_path.parent / "exec-config.json"
    _write_json(config_path, exec_config)
    return [*harbor, "exec", "--config", str(config_path.resolve())]


def _base_command(
    harbor: list[str],
    task_root: Path,
    prompt_path: Path,
    jobs_root: Path,
    tasks_dir: Path,
    job_name: str,
    config: dict[str, Any],
) -> list[str]:
    agent = effective_harbor_agent(config)
    command = [
        *harbor,
        "exec",
        "--path",
        str(task_root.resolve()),
        "--no-scan",
        "--instruction-path",
        str(prompt_path.resolve()),
        "--workdir",
        "/app",
        "--tasks-dir",
        str(tasks_dir.resolve()),
        "--agent",
        agent,
        "--jobs-dir",
        str(jobs_root.resolve()),
        "--job-name",
        job_name,
        "--n-concurrent",
        "1",
        "--n-attempts",
        "1",
        "--max-retries",
        str(_nonnegative_int(config.get("max_retries"), 0)),
    ]
    environment = config.get("environment")
    if environment:
        command.extend(["--env", str(environment)])
    environment_kwargs = config.get("environment_kwargs")
    if isinstance(environment_kwargs, dict):
        for key in sorted(environment_kwargs):
            value = environment_kwargs[key]
            command.extend(["--environment-kwarg", f"{key}={json.dumps(value, separators=(',', ':'))}"])
    image = config.get("image")
    if image:
        command.extend(["--image", str(image)])
    model = config.get("model")
    if model:
        command.extend(["--model", str(model)])
    kwargs = config.get("agent_kwargs")
    if isinstance(kwargs, dict):
        for key, value in kwargs.items():
            encoded = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))
            command.extend(["--ak", f"{key}={encoded}"])
    _append_agent_env(command, config)
    if os.environ.get("EVOLVE_LIVE_OUTPUT") != "1":
        command.append("--quiet")
    return command


def _build_command(
    harbor: list[str],
    bundle: _WorkspaceBundle,
    prompt_path: Path,
    jobs_root: Path,
    tasks_dir: Path,
    job_name: str,
    config: dict[str, Any],
    timeout_s: float,
    *,
    checkout: Path | None = None,
    workspace: Path | None = None,
) -> list[str]:
    agent = effective_harbor_agent(config)
    use_evolved = config.get("use_evolved_agent") is True
    if is_installed_miniswe_agent(agent) or (use_evolved and is_candidate_miniswe_agent(agent)):
        return _installed_miniswe_config_command(
            harbor,
            bundle.task_root,
            prompt_path,
            jobs_root,
            tasks_dir,
            job_name,
            config,
            artifact=_ARTIFACT_SOURCE,
            agent_timeout_s=timeout_s,
            checkout=checkout,
            workspace=workspace,
        )
    command = _base_command(harbor, bundle.task_root, prompt_path, jobs_root, tasks_dir, job_name, config)
    editable_rel = resolve_editable_mutate_agent_source(checkout, config) if checkout is not None else None
    if editable_rel:
        command.extend(["--ae", f"{EDITABLE_MUTATE_AGENT_SOURCE_ENV}=/app/task/workspace/{editable_rel}"])
    workdir_index = command.index("--workdir")
    command[workdir_index + 1] = _HARBOR_WORKDIR
    tasks_index = command.index("--tasks-dir")
    command[tasks_index:tasks_index] = ["--artifact", _ARTIFACT_SOURCE]
    return command


def _run_timeout() -> float | None:
    try:
        outer = float(os.environ.get("EVOLVE_OPERATOR_TIMEOUT_S", ""))
    except ValueError:
        return None
    return max(0.1, outer - min(5.0, max(0.5, outer * 0.05)))


def _harbor_compose_projects(command: list[str]) -> list[str]:
    jobs_root: Path | None = None
    job_name = ""
    try:
        jobs_root = Path(command[command.index("--jobs-dir") + 1])
    except (ValueError, IndexError):
        try:
            exec_cfg = _read_json(Path(command[command.index("--config") + 1]))
            job_block = ((exec_cfg.get("map") or {}).get("job") or {}) if isinstance(exec_cfg, dict) else {}
            if isinstance(job_block.get("jobs_dir"), str) and job_block["jobs_dir"]:
                jobs_root = Path(job_block["jobs_dir"])
            if isinstance(job_block.get("job_name"), str):
                job_name = job_block["job_name"]
        except (ValueError, IndexError):
            return []
    if jobs_root is None:
        return []
    if not job_name:
        try:
            job_name = command[command.index("--job-name") + 1]
        except (ValueError, IndexError):
            job_name = ""
    search_root = jobs_root / job_name if job_name else jobs_root
    projects: set[str] = set()
    for config_path in search_root.rglob("config.json"):
        payload = _read_json(config_path)
        trial_name = payload.get("trial_name") if isinstance(payload, dict) else None
        if isinstance(trial_name, str) and trial_name:
            projects.add(re.sub(r"[^a-z0-9_-]", "-", f"{trial_name}__env".lower()))
    return sorted(projects)


def _cleanup_harbor_containers(command: list[str], env: dict[str, str]) -> list[str]:
    messages: list[str] = []
    for project in _harbor_compose_projects(command):
        try:
            query = subprocess.run(
                ["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
        except OSError as exc:
            messages.append(f"cleanup query failed for {project}: {exc.__class__.__name__}")
            continue
        if query.returncode != 0:
            messages.append(f"cleanup query failed for {project}: exit {query.returncode}")
            continue
        container_ids = [line.strip() for line in query.stdout.splitlines() if line.strip()]
        if not container_ids:
            continue
        try:
            removed = subprocess.run(
                ["docker", "rm", "-f", *container_ids],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
        except OSError as exc:
            messages.append(f"cleanup remove failed for {project}: {exc.__class__.__name__}")
            continue
        if removed.returncode == 0:
            messages.append(f"cleaned timed-out Harbor project {project}")
        else:
            messages.append(f"cleanup remove failed for {project}: exit {removed.returncode}")
    return messages


def _run_harbor(
    command: list[str],
    checkout: Path,
    log_path: Path,
    env: dict[str, str],
    *,
    timeout_s: float | None = None,
    redaction_environment: Mapping[str, str] | None = None,
) -> tuple[int, float]:
    start = time.monotonic()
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
    chunks: list[str] = []

    def consume_output() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            chunks.append(line)
            if os.environ.get("EVOLVE_LIVE_OUTPUT") == "1":
                print(_redact(line, redaction_environment), end="", flush=True)

    reader = threading.Thread(target=consume_output, daemon=True)
    reader.start()
    try:
        process.wait(timeout=timeout_s if timeout_s is not None else _run_timeout())
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                process.kill()
            process.wait()
        chunks.append("\nharbor mutate runner timed out\n")
        cleanup_messages = _cleanup_harbor_containers(command, env)
        if cleanup_messages:
            chunks.append("\n".join(cleanup_messages) + "\n")
    reader.join()
    wall_s = round(time.monotonic() - start, 6)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(_redact(f"wall_s={wall_s}\n{''.join(chunks)}", redaction_environment))
    log_path.chmod(0o600)
    return (process.returncode if process.returncode is not None else 1), wall_s


def _trial_result(job_dir: Path) -> tuple[Path, dict[str, Any]]:
    matches: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(job_dir.glob("*/result.json")):
        payload = _read_json(path)
        if isinstance(payload, dict) and payload.get("trial_name"):
            matches.append((path.parent, {str(key): value for key, value in payload.items()}))
    if len(matches) != 1:
        raise RuntimeError(f"expected exactly one Harbor mutate trial, found {len(matches)} in {job_dir}")
    return matches[0]


def _artifact_candidate(trial_dir: Path) -> tuple[Path, list[dict[str, Any]]]:
    manifest_path = trial_dir / "artifacts" / "manifest.json"
    payload = _read_json(manifest_path)
    if not isinstance(payload, list):
        raise RuntimeError(f"missing Harbor artifact manifest: {manifest_path}")
    entries = [{str(key): value for key, value in entry.items()} for entry in payload if isinstance(entry, dict)]
    entry = next((item for item in entries if item.get("source") == _ARTIFACT_SOURCE), None)
    if entry is None or entry.get("status") != "ok":
        raise RuntimeError(f"Harbor did not collect a successful {_ARTIFACT_SOURCE} artifact")
    destination = entry.get("destination")
    if not isinstance(destination, str) or not destination:
        raise RuntimeError("Harbor workspace artifact has no destination")
    artifact = (trial_dir / destination).resolve()
    trial_root = trial_dir.resolve()
    if trial_root not in artifact.parents or not artifact.is_dir():
        raise RuntimeError("Harbor workspace artifact escaped the trial or is not a directory")
    return artifact, entries


def _agent_output(trial_dir: Path) -> str:
    for path in sorted((trial_dir / "agent").glob("*.trajectory.json")):
        if path.name == "trajectory.json":
            continue
        raw = _read_json(path)
        messages = raw.get("messages") if isinstance(raw, dict) else None
        if not isinstance(messages, list):
            continue
        preserved: list[str] = []
        for item in messages:
            extra = item.get("extra") if isinstance(item, dict) else None
            response = extra.get("response") if isinstance(extra, dict) else None
            choices = response.get("choices") if isinstance(response, dict) else None
            if not isinstance(choices, list):
                continue
            for choice in choices:
                message = choice.get("message") if isinstance(choice, dict) else None
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, str) and content:
                    preserved.append(content)
        if preserved:
            return preserved[-1]
    payload = _read_json(trial_dir / "agent" / "trajectory.json")
    steps = payload.get("steps") if isinstance(payload, dict) else None
    if not isinstance(steps, list):
        return ""
    messages = [
        str(step.get("message"))
        for step in steps
        if isinstance(step, dict) and step.get("source") == "agent" and step.get("message")
    ]
    return messages[-1] if messages else ""


def _miniswe_exit_status(trial_dir: Path) -> str | None:
    payload = _read_json(trial_dir / "agent" / "mini-swe-agent.trajectory.json")
    messages = payload.get("messages") if isinstance(payload, dict) else None
    if not isinstance(messages, list):
        return None
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "exit":
            continue
        extra = message.get("extra")
        exit_status = extra.get("exit_status") if isinstance(extra, dict) else None
        if isinstance(exit_status, str):
            return exit_status
        content = message.get("content")
        return str(content) if content else None
    return None


def _readonly_artifact_output(trial_dir: Path, filename: str = _READONLY_REPORT) -> str:
    payload = _read_json(trial_dir / "artifacts" / "manifest.json")
    entries = [entry for entry in payload if isinstance(entry, dict)] if isinstance(payload, list) else []
    entry = next((item for item in entries if item.get("source") == _READONLY_ARTIFACT_SOURCE), None)
    if entry is None or entry.get("status") != "ok":
        raise RuntimeError("Harbor did not collect AHE debugger artifacts")
    destination = entry.get("destination")
    if not isinstance(destination, str) or not destination:
        raise RuntimeError("Harbor AHE debugger artifact has no destination")
    artifact_dir = (trial_dir / destination).resolve()
    trial_root = trial_dir.resolve()
    if trial_root != artifact_dir and trial_root not in artifact_dir.parents:
        raise RuntimeError("Harbor AHE debugger artifact escaped the trial")
    report = artifact_dir / filename
    if not report.is_file():
        raise RuntimeError(f"missing AHE debugger report: {filename}")
    output = report.read_text().strip()
    if not output:
        raise RuntimeError(f"empty AHE debugger report: {filename}")
    return output


def _uses_miniswe_artifact(agent: object, *, use_evolved_agent: bool = False) -> bool:
    return uses_miniswe_submission(agent) or (use_evolved_agent and is_candidate_miniswe_agent(agent))


def _usage(payload: dict[str, Any], wall_s: float) -> dict[str, Any]:
    result = payload.get("agent_result")
    result = result if isinstance(result, dict) else {}
    return {
        "usd": result.get("cost_usd") if isinstance(result.get("cost_usd"), (int, float)) else 0,
        "wall_s": wall_s,
        "input_tokens": result.get("n_input_tokens"),
        "cache_tokens": result.get("n_cache_tokens"),
        "output_tokens": result.get("n_output_tokens"),
    }


def run_readonly_agent(
    checkout: Path,
    prompt: str,
    ctx: OperatorContext,
    *,
    output_dir: Path,
    job_name: str,
    timeout_s: float,
    input_files: dict[str, str] | None = None,
    response_file: str | None = None,
) -> AgentRunResult:
    """Run one evidence-only Harbor agent and return its final response."""
    usage: dict[str, Any] = {"usd": 0, "wall_s": 0}
    output = ""
    returncode = 1
    redaction_environment: Mapping[str, str] = os.environ
    try:
        if "agent_pythonpath" in ctx.config:
            raise ValueError(
                "agent_pythonpath was removed; add the adapter to the workspace pyproject.toml and uv.lock"
            )
        effective_agent = effective_harbor_agent(ctx.config)
        use_evolved = ctx.config.get("use_evolved_agent") is True
        redaction_environment = _redaction_environment(ctx.config)
        harbor, harbor_env = uv_run(ctx.workspace, "harbor")
        harbor_env = _harbor_process_env(ctx.config, harbor_env, workspace=ctx.workspace)
        task_root = output_dir / "task"
        prompt_path = output_dir / "prompt.md"
        jobs_root = output_dir / "jobs"
        tasks_dir = output_dir / "tasks"
        task_root.mkdir(parents=True, exist_ok=False)
        (task_root / ".evolve-readonly").write_text("")
        if input_files:
            inputs = task_root / "inputs"
            inputs.mkdir()
            for name, content in input_files.items():
                if Path(name).name != name or name in {".", ".."}:
                    raise ValueError(f"read-only input name must be one relative filename: {name!r}")
                (inputs / name).write_text(content)
        if response_file is not None and _uses_miniswe_artifact(effective_agent, use_evolved_agent=use_evolved):
            if not re.fullmatch(r"[A-Za-z0-9_-]+[.]json", response_file):
                raise ValueError("expected a JSON response filename")
            prompt += (
                f"\nWrite the complete JSON response to {_READONLY_ARTIFACT_SOURCE}/{response_file}. "
                "Then submit with a standalone Bash call: echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT."
            )
        prompt_path.write_text(prompt.rstrip() + "\n")
        _write_json(
            output_dir / "instruction-transport.json",
            _instruction_transport(effective_agent, prompt_path, use_evolved_agent=use_evolved),
        )
        if use_evolved and is_candidate_miniswe_agent(effective_agent):
            command = _installed_miniswe_config_command(
                harbor,
                task_root,
                prompt_path,
                jobs_root,
                tasks_dir,
                job_name,
                ctx.config,
                artifact=None,
                agent_timeout_s=timeout_s,
                checkout=checkout,
                workspace=ctx.workspace,
            )
        else:
            command = _base_command(harbor, task_root, prompt_path, jobs_root, tasks_dir, job_name, ctx.config)
        _write_json(
            output_dir / "command.json",
            [_redact(arg, redaction_environment) for arg in command],
        )
        returncode, wall_s = _run_harbor(
            command,
            checkout,
            output_dir / "harbor.log",
            harbor_env,
            timeout_s=timeout_s,
            redaction_environment=redaction_environment,
        )
        usage["wall_s"] = wall_s
        trial_dir, trial = _trial_result(jobs_root / job_name)
        usage = _usage(trial, wall_s)
        _write_json(output_dir / "trial.json", trial)
        if (
            response_file
            and _uses_miniswe_artifact(effective_agent, use_evolved_agent=use_evolved)
            and _miniswe_exit_status(trial_dir) != "Submitted"
        ):
            raise RuntimeError("MiniSWE analysis did not submit its response")
        output = (
            _readonly_artifact_output(trial_dir, response_file or _READONLY_REPORT)
            if _uses_miniswe_artifact(effective_agent, use_evolved_agent=use_evolved)
            else _agent_output(trial_dir).strip()
        )
        if returncode != 0:
            raise RuntimeError(f"harbor exec exited {returncode}")
        if trial.get("exception_info") not in (None, {}):
            raise RuntimeError(
                f"Harbor read-only trial failed: {_redact(str(trial.get('exception_info')), redaction_environment)}"
            )
        if not output:
            raise RuntimeError("Harbor read-only trial returned no agent response")
        return AgentRunResult(
            stdout=output,
            stderr="",
            output=output,
            returncode=0,
            wall_s=wall_s,
            usage=usage,
        )
    except Exception as exc:
        raise AgentCommandError(
            f"{exc.__class__.__name__}: {_redact(str(exc), redaction_environment)}",
            output=output,
            usage=usage,
            returncode=returncode,
        ) from exc


def run_agent(
    checkout: Path,
    prompt: str,
    ctx: OperatorContext,
    *,
    evidence_packet: str | None = None,
) -> AgentRunResult:
    """Run an isolated Harbor editing agent and install its candidate bundle."""
    parent_ref = patch_parent_ref(checkout, ctx)
    surface = load_surface_policy(checkout)
    harbor_root = ctx.run_dir / "mutate" / "harbor"
    prompt_path = harbor_root / "prompt.md"
    jobs_root = Path(str(ctx.config.get("jobs_dir") or harbor_root / "jobs")).expanduser()
    tasks_dir = harbor_root / "tasks"
    job_name = "mutate-gen-" + re.sub(r"[^A-Za-z0-9_.-]+", "-", ctx.genid)
    usage: dict[str, Any] = {"usd": 0, "wall_s": 0}
    output = ""
    returncode = 1
    bundle: _WorkspaceBundle | None = None
    redaction_environment: Mapping[str, str] = os.environ
    try:
        if "agent_pythonpath" in ctx.config:
            raise ValueError(
                "agent_pythonpath was removed; add the adapter to the workspace pyproject.toml and uv.lock"
            )
        effective_agent = effective_harbor_agent(ctx.config)
        use_evolved = ctx.config.get("use_evolved_agent") is True
        redaction_environment = _redaction_environment(ctx.config)
        bundle = _prepare_bundle(
            checkout,
            ctx,
            ctx.config.get("editable_roots", ["target"]),
            surface,
            prompt=prompt,
            evidence_packet=evidence_packet,
        )
        if (jobs_root / job_name).exists():
            raise RuntimeError(f"Harbor mutate job already exists: {jobs_root / job_name}")
        harbor, harbor_env = uv_run(ctx.workspace, "harbor")
        harbor_env = _harbor_process_env(ctx.config, harbor_env, workspace=ctx.workspace)
        prompt_path.parent.mkdir(parents=True, exist_ok=True)
        evidence_contract = (
            "It contains the selected parent, full Git history, configuration, archive, evaluator, and complete "
            "run evidence, including gate/sealed data."
            if _expose_gate_data(ctx.config)
            else "It contains the selected parent, a clean Git baseline, configuration, and current/prior "
            "generations' train rollout, trace-analysis, and feedback evidence. Evaluator files, task partitions, "
            "archive records, selection artifacts, and gate/sealed evaluations are intentionally unavailable."
        )
        return_contract = (
            "Runtime evidence edits are discarded; only configured editable roots and the current generation's "
            "durable artifact directory are imported after the complete workspace artifact passes the surface gate. "
            "User and prior-generation durable artifacts are read-only from the runner's perspective."
        )
        if evidence_packet is not None:
            evidence_contract = "It contains the candidate and the supplied training-evidence.json only."
            return_contract = "The runner imports changes to the configured editable roots after the surface check."
        instruction = (
            prompt.rstrip() + "\n\n# Harbor Runner Contract\n\n"
            f"The disposable experiment workspace is at `{_ARTIFACT_SOURCE}`. {evidence_contract} "
            "Work in that directory normally. "
            f"Edit only paths allowed by the supplied surface rules. {return_contract} "
            "Before finishing, remove generated virtual environments and caches inside editable roots (for example "
            "target/.venv, __pycache__, .pytest_cache, .ruff_cache, and .mypy_cache); returned editable roots must "
            "contain no symlinks.\n"
        )
        prompt_path.write_text(instruction)
        _write_json(
            harbor_root / "instruction-transport.json",
            _instruction_transport(effective_agent, prompt_path, use_evolved_agent=use_evolved),
        )
        command = _build_command(
            harbor,
            bundle,
            prompt_path,
            jobs_root,
            tasks_dir,
            job_name,
            ctx.config,
            ctx.timeout_s,
            checkout=checkout,
            workspace=ctx.workspace,
        )
        _write_json(
            harbor_root / "command.json",
            [_redact(arg, redaction_environment) for arg in command],
        )
        returncode, wall_s = _run_harbor(
            command,
            checkout,
            harbor_root / "harbor.log",
            harbor_env,
            timeout_s=_mutate_process_timeout_s(ctx.config, ctx.timeout_s),
            redaction_environment=redaction_environment,
        )
        usage["wall_s"] = wall_s
        trial_dir, trial = _trial_result(jobs_root / job_name)
        usage = _usage(trial, wall_s)
        _write_json(
            harbor_root / "trial.json",
            {
                "trial_name": trial.get("trial_name"),
                "agent_info": trial.get("agent_info"),
                "agent_result": trial.get("agent_result"),
                "exception_info": trial.get("exception_info"),
                "verifier_result": trial.get("verifier_result"),
                "result_path": str(trial_dir / "result.json"),
            },
        )
        if returncode != 0:
            raise RuntimeError(f"harbor exec exited {returncode}; see {harbor_root / 'harbor.log'}")
        if trial.get("exception_info") not in (None, {}):
            raise RuntimeError(
                f"Harbor mutate trial failed: {_redact(str(trial.get('exception_info')), redaction_environment)}"
            )
        if _uses_miniswe_artifact(effective_agent, use_evolved_agent=use_evolved):
            exit_status = _miniswe_exit_status(trial_dir)
            if exit_status != "Submitted":
                raise RuntimeError(
                    "Harbor MiniSwe mutate runner did not submit successfully: "
                    f"exit_status={_redact(str(exit_status or 'missing'), redaction_environment)}"
                )
        artifact, manifest = _artifact_candidate(trial_dir)
        _write_json(harbor_root / "artifact-manifest.json", manifest)
        output = _agent_output(trial_dir)
        _install_bundle(
            checkout,
            artifact,
            bundle,
            parent_ref,
            surface,
            artifact_workspace=ctx.workspace if evidence_packet is None else None,
            genid=ctx.genid,
        )
        return AgentRunResult(
            stdout=output,
            stderr="",
            output=output,
            returncode=0,
            wall_s=float(usage.get("wall_s") or 0),
            usage=usage,
        )
    except Exception as exc:
        _write_json(
            harbor_root / "error.json",
            {
                "message": _redact(str(exc), redaction_environment),
                "returncode": returncode,
                "type": exc.__class__.__name__,
            },
        )
        raise AgentCommandError(
            f"{exc.__class__.__name__}: {_redact(str(exc), redaction_environment)}",
            output=output,
            usage=usage,
            returncode=returncode,
        ) from exc
    finally:
        if bundle is not None:
            shutil.rmtree(bundle.staging, ignore_errors=True)
