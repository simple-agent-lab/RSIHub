"""Editable component vocabulary K, structural subset K_STR, and diff verification.

Implements RRSI's evidence-aware component tagging: every declared edit tag is
validated against K and verified against concrete diff signals so a mislabelled
prompt tweak cannot masquerade as a structural mechanism (skill, memory,
client_tool, subagent) to game novelty or a reserved exploration slot.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

K: tuple[str, ...] = (
    "prompt",
    "control_flow",
    "config",
    "output_plumbing",
    "context_mgmt",
    "client_tool",
    "skill",
    "memory",
    "subagent",
)

K_STR: tuple[str, ...] = (
    "client_tool",
    "skill",
    "memory",
    "subagent",
)

SignalRule = tuple[str, tuple[str, ...]]

# Structural & target-aware diff signals for RSIHub Codex and MiniSWE harnesses.
GENERIC_SIGNALS: tuple[SignalRule, ...] = (
    (
        "skill",
        (
            r"(?:^|[ /])target/skills/",
            r"(?:^|[ /])skills/[^/\s]+/SKILL\.md\b",
            r"\bSkillRegistry\b",
            r"\bskill_use\b",
            r"\bskill_catalog\b",
            r"\bupload_skills\b",
        ),
    ),
    (
        "memory",
        (
            r"(?:^|[ /])target/memory/",
            r"(?:^|[ /])memory/[^\s]+\.(?:jsonl|json|md)\b",
            r"\bMemory\(",
            r"\.remember\(",
            r"\.recall\(",
            r"_STATE_DIR\b",
        ),
    ),
    (
        "client_tool",
        (
            r"(?:^|[ /])target/tools/",
            r"(?:^|[ /])target/plugins/.*/tools/",
            r"\bTOOL_SPEC\b",
            r"\bToolRegistry\b",
            r"\bregister_tool\b",
            r"\btool_spec\b",
            r"\bCLIENT_TOOLS\b",
            r"\bmcp_servers\b",
        ),
    ),
    (
        "subagent",
        (
            r"(?:^|[ /])target/subagents/",
            r"\bSUBAGENT\.md\b",
            r"\bsubcall\(",
            r"\bsub_agent\b",
            r"\bsubagent\b",
        ),
    ),
    (
        "context_mgmt",
        (
            r"(?:^|[ /])target/context/",
            r"\bcondense\(",
            r"\bgroup_turns\b",
            r"\b_summarize\b",
            r"\bsummariz(?:e|ation|er)\b",
            r"\bcompaction\b",
            r"\bcontext_window\b",
            r"\bunwind\b",
            r"\bfree_tokens\b",
        ),
    ),
    (
        "output_plumbing",
        (
            r"\b_limit_output_length\b",
            r"\bMAX_OUTPUT\b",
            r"\bmax_output\b",
            r"\bobservation_template\b",
            r"\bformat_observation\b",
            r"\bterminal_output\b",
            r"\btruncat(?:e|ed|ion)\b",
            r"\bhead_tail\b",
        ),
    ),
    (
        "control_flow",
        (
            r"(?:^|[ /])target/hooks/",
            r"(?:^|[ /])target/plugins/",
            r"(?:^|[ /])target/agent\.py\b",
            r"(?:^|[ /])target/src/minisweagent/agents/",
            r"\bdef step\(",
            r"\bdef run\(",
            r"\bdef query\(",
            r"\b_run_agent_loop\b",
            r"\bpre_tool_use\b",
            r"\bpost_tool_use\b",
            r"\bon_task_start\b",
            r"\bis_task_complete\b",
        ),
    ),
    (
        "config",
        (
            r"(?:^|[ /])config\.toml\b",
            r"^[+-]\s*[A-Za-z_][A-Za-z0-9_]*\s*[:=]\s*\d+(?:\.\d+)?\s*(?:#.*)?$",
            r"\bstep_limit\b",
            r"\bcost_limit\b",
            r"\btimeout\b",
            r"\bthreshold\b",
            r"\bmax_bytes\b",
        ),
    ),
    (
        "prompt",
        (
            r"(?:^|[ /])target/prompt\.md\b",
            r"(?:^|[ /])mini\.yaml\b",
            r"\bsystem_template\b",
            r"\binstance_template\b",
            r"\bformat_error_template\b",
            r"templates/.*\.txt",
        ),
    ),
)

_STRING_OR_PROSE_LINE = re.compile(r"""^[+-]\s*(?:[frb]?["']|\"\"\"|'''|#|- |\* |\d+\. )""")
_DIFF_FILE_HEADER = re.compile(r"^\+\+\+\s+(?:b/)?(.+)$")


def changed_files_in_diff(diff: str) -> list[str]:
    """Extract normalized relative file paths from unified diff ``+++`` headers."""
    files: list[str] = []
    for line in diff.splitlines():
        match = _DIFF_FILE_HEADER.match(line.strip())
        if not match:
            continue
        raw = match.group(1).strip()
        if raw == "/dev/null":
            continue
        if raw not in files:
            files.append(raw)
    return files


def _changed_lines(diff: str) -> list[str]:
    return [
        line
        for line in diff.splitlines()
        if (line.startswith("+") or line.startswith("-"))
        and not line.startswith("+++")
        and not line.startswith("---")
        and line[1:].strip()
    ]


def text_only(diff: str) -> bool:
    """True when the diff modifies only prompt prose, string literals, or comments."""
    files = changed_files_in_diff(diff)
    # Structural directories (skills, memory, tools, subagents, context, hooks) are not plain prompt tweaks.
    for path in files:
        parts = Path(path).parts
        if any(seg in {"skills", "memory", "tools", "subagents", "context", "hooks", "plugins"} for seg in parts):
            return False
    if files and all(path.endswith(("prompt.md", "knowledge.md")) for path in files):
        return True
    changed = _changed_lines(diff)
    if not changed:
        return False
    if files and all(path.endswith(".py") for path in files):
        return all(_STRING_OR_PROSE_LINE.match(line) or line[1:].lstrip().startswith("#") for line in changed)
    return False


def _matches_any(patterns: Sequence[str], diff: str) -> bool:
    return any(re.search(pattern, diff, flags=re.MULTILINE) for pattern in patterns)


def classify_diff(diff: str, domain_signals: Sequence[SignalRule] | None = None) -> str:
    """Classify a unified diff into the first matching component in ``K`` (default ``'prompt'``)."""
    rules = tuple(domain_signals or ()) + GENERIC_SIGNALS
    # Structural components take precedence over text_only heuristics when dedicated files are touched.
    for component, patterns in rules:
        if component in K_STR and _matches_any(patterns, diff):
            return component
    if text_only(diff):
        return "prompt"
    for component, patterns in rules:
        if _matches_any(patterns, diff):
            return component
    return "prompt"


def has_evidence(
    component: str,
    diff: str,
    domain_signals: Sequence[SignalRule] | None = None,
) -> bool:
    """Return True iff ``diff`` contains concrete evidence for ``component``."""
    comp = component.strip().lower()
    if comp not in K or not diff.strip():
        return False
    if comp == "prompt" and text_only(diff):
        return True
    rules = tuple(domain_signals or ()) + GENERIC_SIGNALS
    for rule_comp, patterns in rules:
        if rule_comp == comp and _matches_any(patterns, diff):
            return True
    return False


def normalize(
    declared: str | None,
    diff: str,
    domain_signals: Sequence[SignalRule] | None = None,
) -> str:
    """Validate ``declared`` against ``K`` and ``diff``; re-tag from diff when unverified."""
    candidate = (declared or "").strip().lower()
    if candidate in K and has_evidence(candidate, diff, domain_signals):
        return candidate
    return classify_diff(diff, domain_signals)


def novelty(edit_components: Sequence[str], incumbent_counts: dict[str, int]) -> int:
    """Return ``nu(l')``: count of distinct structural components never previously accepted in the incumbent."""
    return sum(1 for comp in set(edit_components) if comp in K_STR and int(incumbent_counts.get(comp, 0)) == 0)
