"""Check function ownership and compose independent edits into the native harness."""

import ast
import copy
import json
from pathlib import Path
from textwrap import indent

import yaml

from . import MODULES

AGENT = Path("target/src/minisweagent/agents/default.py")
MINI = Path("target/src/minisweagent/config/mini.yaml")
CODEX = Path("target/prompt.md")
METHODS = {
    "agent_loop": {"run", "step"},
    "tools": {"execute_actions", "execute_action"},
    "observation": {"get_observation", "format_observation"},
    "context_mgmt": {"add_messages", "get_messages", "add_message"},
    "verification": {"is_done", "check_completion"},
}
START = "<modular-rsi>"
END = "</modular-rsi>"


def library_path(module):
    return Path("target/modular_rsi") / (module + ".json")


def ownership(root):
    names = set()
    if (root / AGENT).is_file():
        names = set(methods((root / AGENT).read_text()))
    return {
        m: {"policy_file": str(library_path(m)), "allowed_methods": sorted(names & allowed)}
        for m, allowed in METHODS.items()
    }


def methods(source):
    return {
        node.name: node
        for cls in ast.parse(source).body
        if isinstance(cls, ast.ClassDef) and cls.name == "DefaultAgent"
        for node in cls.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def masked(source, allowed):
    tree = ast.parse(source)
    for cls in tree.body:
        if isinstance(cls, ast.ClassDef) and cls.name == "DefaultAgent":
            for node in cls.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in allowed:
                    node.body = []
    return ast.dump(tree)


def policy(data):
    if (
        not isinstance(data, dict)
        or set(data) != {"functions"}
        or not isinstance(data["functions"], list)
        or not data["functions"]
    ):
        raise ValueError("Expected a non-empty function library")
    names = set()
    for f in data["functions"]:
        if not isinstance(f, dict) or set(f) != {"name", "when", "behavior"}:
            raise ValueError("Expected name, when and behavior")
        for value in f.values():
            if (
                not isinstance(value, str)
                or not value.strip()
                or any(s in value for s in (START, END, "{{", "{%", "{#"))
            ):
                raise ValueError("Invalid policy text")
        if f["name"] in names:
            raise ValueError("Duplicate function")
        names.add(f["name"])
    return data


def extract(base, branch, module, changed):
    """Only policy entries and bodies of existing owned methods may cross the lane boundary."""
    path = library_path(module)
    if not changed or set(changed) - {str(path), str(AGENT)}:
        raise ValueError("Empty or out-of-module edit")
    result = {"module": module, "methods": {}}
    for name in changed:
        file = branch / name
        if not file.is_file() or file.is_symlink() or not file.resolve().is_relative_to(branch.resolve()):
            raise ValueError("Expected a regular module file")
        if name == str(path):
            result["policy"] = policy(json.loads(file.read_text()))
        else:
            old = (base / AGENT).read_text()
            new = file.read_text()
            compile(new, str(AGENT), "exec")
            allowed = METHODS[module]
            if masked(old, allowed) != masked(new, allowed):
                raise ValueError("Change outside an owned method body")
            originals = methods(old)
            for key, node in methods(new).items():
                if key in allowed and ast.dump(originals[key]) != ast.dump(node):
                    result["methods"][key] = "".join(new.splitlines(True)[node.lineno - 1 : node.end_lineno])
    if "policy" not in result and not result["methods"]:
        raise ValueError("No functional change")
    return result


def _replace_system_template(source, config):
    """Preserve unrelated YAML exactly so a reviewer sees only the module policy."""
    tree = yaml.compose(source, Loader=yaml.SafeLoader)
    agent = next(value for key, value in tree.value if key.value == "agent")
    key, node = next(pair for pair in agent.value if pair[0].value == "system_template")
    start, end = node.start_mark.index, node.end_mark.index
    template = config["agent"]["system_template"]
    if agent.flow_style or node.style not in ("|", ">"):
        replacement = json.dumps(template, ensure_ascii=False)
    else:
        scalar = yaml.safe_dump(template, default_style="|", allow_unicode=True)
        first, _, rest = scalar.partition("\n")
        replacement = first + "\n" + indent(rest, " " * key.start_mark.column)
        if not source[start:end].endswith("\n"):
            replacement = replacement.removesuffix("\n")
    updated = source[:start] + replacement + source[end:]
    if yaml.safe_load(updated) != config:
        raise ValueError("Module rendering changed unrelated configuration")
    return updated


def render(root):
    """Expose the same task-conditioned library to the acting model during Train and evaluation."""
    blocks = []
    for module in MODULES:
        path = root / library_path(module)
        if path.exists():
            for f in policy(json.loads(path.read_text()))["functions"]:
                blocks.append(f"- {module}.{f['name']} | When {f['when']} | {f['behavior']}")
    if not blocks:
        return
    block = "\n".join(
        [START, "Select only routines whose conditions apply to the current task. Ignore the rest.", *blocks, END, ""]
    )
    if (root / CODEX).is_file():
        path = root / CODEX
        original = path.read_text()
    else:
        path = root / MINI
        source = path.read_text()
        config = yaml.safe_load(source)
        original = config["agent"]["system_template"]
    if original.startswith(START + "\n"):
        _, sep, original = original.partition(END + "\n")
        if not sep:
            raise ValueError("Unclosed module library")
    if path == root / CODEX:
        path.write_text(block + original)
    else:
        config["agent"]["system_template"] = block + original
        path.write_text(_replace_system_template(source, config))


def compose(root, updates):
    """Rebuild from a clean parent. Never apply an entire editor working tree."""
    replacements = {}
    modules = set()
    for change in updates:
        name = change["module"]
        if name in modules or name not in MODULES:
            raise ValueError("Ambiguous module ownership")
        modules.add(name)
        if "policy" in change:
            dest = root / library_path(name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(json.dumps(policy(change["policy"]), ensure_ascii=False, indent=2) + "\n")
        for key, body in change["methods"].items():
            if key not in METHODS[name] or key in replacements:
                raise ValueError("Method ownership conflict")
            replacements[key] = body
    if replacements:
        old = (root / AGENT).read_text()
        lines = old.splitlines(True)
        nodes = methods(old)
        for key in sorted(replacements, key=lambda k: -nodes[k].lineno):
            node = nodes[key]
            lines[node.lineno - 1 : node.end_lineno] = [replacements[key].rstrip() + "\n"]
        text = "".join(lines)
        compile(text, str(AGENT), "exec")
        if masked(old, replacements) != masked(text, replacements):
            raise ValueError("Composition changed another method")
        (root / AGENT).write_text(text)
    if any("policy" in change for change in updates):
        render(root)


def refine(updates, decision):
    """Retire an update or merge redundant policy functions without adding new slots."""
    by_name = {u["module"]: copy.deepcopy(u) for u in updates}
    retire = decision.get("retire", [])
    if not isinstance(retire, list) or not all(isinstance(m, str) and m in by_name for m in retire):
        raise ValueError("Unknown retirement")
    for name in set(retire):
        del by_name[name]
    revisions = decision.get("refine", {})
    if not isinstance(revisions, dict):
        raise ValueError("Expected a map of revised policies")
    for name, replacement in revisions.items():
        if name not in by_name or "policy" not in by_name[name]:
            raise ValueError("Unknown policy")
        original = {f["name"] for f in by_name[name]["policy"]["functions"]}
        if not {f["name"] for f in policy(replacement)["functions"]} <= original:
            raise ValueError("Integration cannot add a function")
        by_name[name]["policy"] = replacement
    return list(by_name.values())
