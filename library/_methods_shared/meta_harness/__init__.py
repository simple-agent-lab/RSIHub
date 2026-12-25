"""Meta-Harness search history. Index only Train trials, with one source tree per variant."""

import io
import subprocess
import tempfile
from pathlib import Path
from statistics import mean

from library._methods_shared.harness_search.trials import read, save


def snapshot(checkout, genid, output):
    # Git archive honors export-ignore and export-subst, which can change the measured source.
    tree = subprocess.check_output(["git", "ls-tree", "-rz", f"gen/{genid}", "--", "target"], cwd=checkout)
    files = []
    for raw in tree.split(b"\0"):
        if not raw:
            continue
        metadata, filename = raw.split(b"\t", 1)
        mode, _, oid = metadata.split()
        if mode in (b"100644", b"100755"):
            files.append((mode, oid, Path(filename.decode(errors="surrogateescape"))))
    blobs = io.BytesIO(
        subprocess.check_output(
            ["git", "cat-file", "--batch"], cwd=checkout, input=b"".join(oid + b"\n" for _, oid, _ in files)
        )
    )
    for mode, oid, path in files:
        obj, kind, size = blobs.readline().split()
        if obj != oid or kind != b"blob" or path.parts[0] != "target" or ".." in path.parts:
            raise ValueError("Invalid source entry in Meta-Harness history")
        content = blobs.read(int(size))
        if blobs.read(1) != b"\n":
            raise ValueError("Truncated source entry in Meta-Harness history")
        destination = output / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)
        if mode == b"100755":
            destination.chmod(destination.stat().st_mode | 0o100)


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
    if root.exists() or root.is_symlink():
        # A proposal may already have written its own files in this generation's artifact directory.
        root = Path(tempfile.mkdtemp(dir=root.parent, prefix=root.name + "-"))
        relative = root.relative_to(workspace)
    snapshot(checkout, genid, root)
    save(root / "cases.json", cases)
    return entry(genid, parent, scores, relative, cases)
