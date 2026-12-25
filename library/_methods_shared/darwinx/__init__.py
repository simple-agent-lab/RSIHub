"""DarwinX population, selection pressure and evidence routing."""

import json
from collections import Counter
from math import fsum
from statistics import mean

from library._methods_shared.harness_search.trials import read


def solved(rates):
    return {task for task, rate in rates.items() if rate == 1}


def protected_baseline(before, plan):
    """A noisy rerun cannot erase an archived reliable solve or earn credit for recovering it."""
    reliable = set(plan.get("parent_solves", []))
    if not reliable <= before.keys():
        raise ValueError("Archived parent solves do not match the Train split")
    return {task: 1 if task in reliable else score for task, score in before.items()}


def compare(before, after, budget, donor=None):
    """Gain and regression are measured in expected task solves, not percentage points."""
    if (
        not before
        or not after
        or before.keys() != after.keys()
        or (donor is not None and donor.keys() != before.keys())
    ):
        raise ValueError("Expected matched task vectors")
    deltas = [after[k] - v for k, v in before.items()]
    gain = fsum(deltas)
    regression = fsum(-d for d in deltas if d < 0)
    gained = solved(after) - solved(before)
    lost = solved(before) - solved(after)
    missing = ((solved(before) | solved(donor)) - solved(after)) if donor is not None else set()
    kind = ("tradeoff" if gained else "stepping_stone") if lost else ("improver" if gained else "neutral")
    return {
        "gain": gain,
        "regression": regression,
        "gained": sorted(gained),
        "lost": sorted(lost),
        "kind": kind,
        "missing_union": sorted(missing),
        "eligible": gain > 1e-10 and regression <= budget + 1e-10 and not missing,
    }


def population(workspace):
    return [read(path) for path in sorted((workspace / "runs").glob("gen-*/record/node.json"))]


def choose(nodes, eligible, rng, broaden_probability, merge):
    candidates = [n for n in nodes if n["genid"] in eligible and n["confirmed"]]
    children = Counter(n["parent"] for n in nodes)
    broaden = rng.random() < broaden_probability
    if broaden:
        # Give underexplored eligible branches priority, then break ties on gain.
        def key(n):
            return (-children[n["genid"]], n["lineage_gain"], mean(n["rates"].values()))
    else:

        def key(n):
            return (n["lineage_gain"], mean(n["rates"].values()), -children[n["genid"]])

    parent = max(candidates, key=key)
    donor = None
    if merge:
        pairs = []
        for primary in candidates:
            a = solved(primary["rates"])
            for other in nodes:
                if not other["measured"] or primary["rates"].keys() != other["rates"].keys():
                    continue
                b = solved(other["rates"])
                if a - b and b - a:
                    pairs.append(((len(a | b), min(len(a - b), len(b - a)), key(primary)), primary, other))
        if pairs:
            _, parent, donor = max(pairs, key=lambda p: p[0])
    return {
        "parent": parent["genid"],
        "parent_solves": sorted(solved(parent["rates"])),
        "lineage_gain": parent["lineage_gain"],
        "strategy": "merge" if donor else "broaden" if broaden else "exploit",
        "donor": donor["genid"] if donor else None,
        "donor_rates": donor["rates"] if donor else None,
    }


def _tool_failed(observation):
    if isinstance(observation, str):
        try:
            observation = json.loads(observation)
        except json.JSONDecodeError:
            return False
    if not isinstance(observation, dict):
        return False
    return bool(observation.get("error")) or any(
        observation.get(key) not in (None, 0, "0") for key in ("returncode", "exit_code")
    )


def theme(case):
    error = (case.get("exception") or {}).get("type")
    if error:
        return error
    observations = (
        obs
        for step in case.get("trajectory_events", [])
        if isinstance(step, dict)
        for obs in step.get("observations", [])
    )
    if any(map(_tool_failed, case.get("observations", []))) or any(map(_tool_failed, observations)):
        return "tool-error"
    return "wrong-output" if case.get("tool_calls") else "no-tool-evidence"


def signals(cases, rates, teachers):
    themes = Counter()
    routed = {}
    for name, rate in rates.items():
        rows = [(i, c) for i, c in enumerate(cases) if c["task_name"] == name]
        success = [i for i, c in rows if c["reward"] == 1]
        failure = [i for i, c in rows if c["reward"] < 1]
        themes.update(theme(c) for _, c in rows if c["reward"] < 1)
        teacher = teachers.get(name)
        ref = (
            teacher
            if isinstance(teacher, dict) and teacher.get("reward") == 1 and teacher.get("trajectory_events")
            else None
        )
        source = "preserve" if rate == 1 else "self_contrast" if success else "teacher" if ref else "failure"
        routed[name] = {"source": source, "pass_indices": success, "fail_indices": failure}
        if source == "teacher":
            routed[name]["reference"] = ref["trajectory_events"]
    return routed, dict(themes.most_common())
