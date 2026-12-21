"""HyperAgents fixed validation operator."""

from __future__ import annotations

import os
from pathlib import Path

from evolve.frozen import sdk
from evolve.frozen.config import Config
from evolve.frozen.interfaces import ValidateOperator, ValidateResult

CONFIG = Config({})
_IGNORED_DIRS = frozenset(
    {".git", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".hypothesis"}
)


def _python_files(root: Path) -> list[Path]:
    if not root.is_dir() or root.is_symlink():
        return []
    found: list[Path] = []
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(name for name in dirnames if name not in _IGNORED_DIRS)
        current_path = Path(current)
        for filename in sorted(filenames):
            if not filename.endswith(".py"):
                continue
            path = current_path / filename
            if path.is_file() and not path.is_symlink():
                found.append(path)
    return found


class HyperAgentsValidate(ValidateOperator):
    def validate(self, checkout: Path, ctx) -> ValidateResult:
        mutate_script = checkout / "operators" / "mutate.py"
        operator_files = _python_files(checkout / "operators")
        target_files = _python_files(checkout / "target")
        files: list[Path] = []
        seen: set[Path] = set()
        for path in (mutate_script, *operator_files, *target_files):
            if path not in seen:
                seen.add(path)
                files.append(path)
        log = ctx.run_dir / "validate" / "compile.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        checked = []
        try:
            for path in files:
                compile(path.read_bytes(), str(path), "exec")
                checked.append(path.relative_to(checkout).as_posix())
        except (OSError, SyntaxError) as exc:
            relative = path.relative_to(checkout).as_posix()
            log.write_text(f"FAIL {relative}: {exc}\n")
            return ValidateResult(False, f"compile failed for {relative}", ["validate/compile.log"])
        log.write_text("\n".join(f"PASS {path}" for path in checked) + "\n")
        return ValidateResult(True, "operators and task-agent Python compile", ["validate/compile.log"])


if __name__ == "__main__":
    sdk.main(HyperAgentsValidate, config_schema=CONFIG)
