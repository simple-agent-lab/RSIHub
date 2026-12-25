"""Meta-Harness search history. Index only Train trials, with one source tree per variant."""

import io
import subprocess
import tarfile
from pathlib import Path
from statistics import mean

from library._methods_shared.harness_search.trials import read, save


def snapshot(checkout, genid, output):
    data = subprocess.run(
        ["git", "archive", "--format=tar", f"gen/{genid}", "--", "target"],
        cwd=checkout,
        capture_output=True,
        check=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for entry in archive:
            path = Path(entry.name)
            if not entry.isfile() or ".." in path.parts or path.parts[0] != "target":
                continue
            destination = output / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(archive.extractfile(entry).read())


def entry(genid, parent, scores, path, cases):
    return {
        "genid": genid,
        "parent": parent,
        "per_task": scores,
        "avg_pass_rate": mean(scores.values()) if scores else None,
        "source": str(path / "target"),
        "traces": str(path / "cases.json"),
        "trials": len(cases),
        "tokens": sum((c.get("usage") or {}).get(k) or 0 for c in cases for k in ("input_tokens", "output_tokens")),
    }


def history(workspace):
    entries = []
    for filename in (workspace / "runs").glob("gen-*/record/variant.json"):
        entries.append(read(filename))
    return sorted(entries, key=lambda e: tuple(int(n) for n in e["genid"].split("-")))


def frontier(entries):
    leaders = {}
    for candidate in entries:
        if candidate["avg_pass_rate"] is None:
            continue
        for name, score in {**candidate["per_task"], "_best": candidate["avg_pass_rate"]}.items():
            if name not in leaders or score > leaders[name]["pass_rate"]:
                leaders[name] = {"genid": candidate["genid"], "pass_rate": score}
    return leaders


def publish(workspace, checkout, relative, genid, parent, scores, cases):
    root = workspace / relative
    snapshot(checkout, genid, root)
    save(root / "cases.json", cases)
    return entry(genid, parent, scores, relative, cases)
