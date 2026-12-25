"""Functional ownership and contrastive attribution for ModularRSI."""

from collections import defaultdict

from library._methods_shared.harness_search.trials import execution_failed, read

MODULES = {
    "agent_loop": "Plan, act, recover and coordinate the reasoning loop.",
    "tools": "Choose tools, construct invocations and validate arguments.",
    "observation": "Filter and present feedback from the environment.",
    "context_mgmt": "Retain, retrieve or compress interaction history.",
    "verification": "Detect completion and decide when to keep working.",
}


def trajectory_memory(ctx):
    """Fetch the most recent success for each task from earlier Train runs only."""
    memory = {}
    runs = ctx.workspace / "runs"
    prior = sorted(
        (p for p in runs.glob("gen-*") if p.name[4:].isdigit() and int(p.name[4:]) < int(ctx.genid)),
        key=lambda p: int(p.name[4:]),
    )
    for run in prior:
        for stage in ("rollout", "validate/rollout"):
            for case in read(run / stage / "cases.json", []):
                if case.get("reward") == 1 and case.get("outcome") == "passed" and not execution_failed([case]):
                    memory[case["task_name"]] = {"source": f"{run.name}/{stage}", "trial": case}
    return memory


def group_cases(cases, memory):
    tasks = {}
    for case in cases:
        if case["reward"] not in (0, 1):
            raise ValueError("Contrastive analysis requires binary rewards")
        trials = tasks.setdefault(case["task_name"], {"trials": {}})["trials"]
        trials[str(len(trials))] = case
    for name, group in tasks.items():
        values = {c["reward"] for c in group["trials"].values()}
        if values == {1}:
            mode = "efficiency"
        elif values == {0, 1}:
            mode = "contrast"
        elif name in memory:
            mode = "historical_contrast"
            group["history_source"] = memory[name]["source"]
            group["trials"]["history"] = memory[name]["trial"]
        else:
            mode = "failure"
        group["mode"] = mode
    return tasks


def supported(finding, groups):
    if not isinstance(finding, dict) or any(
        not isinstance(finding.get(k), str) or not finding[k].strip()
        for k in ("task", "module", "function", "mechanism", "evidence", "change")
    ):
        return False
    group = groups.get(finding["task"])
    cites = finding.get("trials")
    if not group or finding["module"] not in MODULES or not isinstance(cites, list) or not cites:
        return False
    trials = group["trials"]
    if not all(str(t) in trials for t in cites):
        return False
    return {trials[str(t)]["reward"] for t in cites} == {trial["reward"] for trial in trials.values()}


def rank(findings, clusters):
    """Semantic grouping cannot change attribution or count a repeated task twice."""
    buckets = defaultdict(list)
    consumed = set()
    for ids in clusters:
        if not isinstance(ids, list) or not ids or not all(type(i) is int and 0 <= i < len(findings) for i in ids):
            raise ValueError("Unknown finding in cluster")
        if len(set(ids)) != len(ids) or consumed.intersection(ids):
            raise ValueError("Duplicate finding in cluster")
        consumed.update(ids)
        group = [findings[i] for i in ids]
        keys = {(f["module"], f["function"]) for f in group}
        if len(keys) != 1:
            raise ValueError("Different module or function in cluster")
        module, function = keys.pop()
        votes = len({f["task"] for f in group})
        buckets[module].append({"function": function, "votes": votes, "findings": group})
    if consumed != set(range(len(findings))):
        raise ValueError("Unassigned findings")
    return {m: sorted(items, key=lambda x: -x["votes"])[:10] for m, items in buckets.items()}
