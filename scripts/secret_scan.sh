#!/usr/bin/env bash
set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"
root="$(git rev-parse --show-toplevel)"
cd "$root"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

python3 - "$root" "$tmp" <<'PY'
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

root = Path(sys.argv[1])
tmp = Path(sys.argv[2])


def git_bytes(*args):
    return subprocess.run(
        ["git", *args], cwd=root, stdout=subprocess.PIPE, check=True
    ).stdout


index_records = []
for record in git_bytes("ls-files", "-s", "-z").split(b"\0"):
    if not record:
        continue
    metadata, path = record.split(b"\t", 1)
    mode, object_id, stage = metadata.split(b" ")
    index_records.append((mode, object_id, stage, path))

conflicts = [item for item in index_records if item[2] != b"0"]
if conflicts:
    for _mode, _object_id, stage, path in conflicts:
        print(f"索引未合并：{os.fsdecode(path)} (stage {stage.decode()})", file=sys.stderr)
    sys.exit(2)

worktree_paths = []
for record in git_bytes("ls-files", "-c", "-z").split(b"\0"):
    if record and record != b".secrets.baseline":
        worktree_paths.append(record)
for record in git_bytes("ls-files", "-o", "--exclude-standard", "-z").split(b"\0"):
    if record and record != b".secrets.baseline" and record not in worktree_paths:
        worktree_paths.append(record)

regular_worktree = []
links = []
for raw_path in worktree_paths:
    path = os.fsdecode(raw_path)
    if os.path.islink(root / path):
        target = Path(os.path.realpath(root / path))
        if target.is_file() or target.is_dir():
            links.append((path, target))
    elif (root / path).is_file():
        regular_worktree.append(path)

index_root = tmp / "index"
index_paths = []
for mode, object_id, _stage, raw_path in index_records:
    if raw_path == b".secrets.baseline" or mode not in {b"100644", b"100755", b"120000"}:
        continue
    path = os.fsdecode(raw_path)
    destination = index_root / path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(git_bytes("cat-file", "blob", object_id.decode()))
    index_paths.append(path)

def abort_unreadable(error):
    filename = getattr(error, "filename", None) or error
    detail = getattr(error, "strerror", None) or error
    print(f"无法读取目录：{filename} ({detail})", file=sys.stderr)
    sys.exit(1)


link_scans = []
for number, (original_path, target) in enumerate(links, 1):
    link_root = tmp / "links" / str(number)
    link_root.mkdir(parents=True)
    staged_files = []
    if target.is_file():
        staged_files.append((original_path, target))
    else:
        for directory, dirnames, filenames in os.walk(
            target, followlinks=True, onerror=abort_unreadable,
        ):
            relative_dir = Path(directory).relative_to(target)
            ancestors = {
                os.path.realpath(target / parent)
                for parent in (relative_dir, *relative_dir.parents)
            }
            dirnames[:] = sorted(
                name for name in dirnames
                if os.path.realpath(Path(directory) / name) not in ancestors
            )
            for filename in sorted(filenames):
                source = Path(directory) / filename
                if not source.is_file():
                    continue
                relative = source.relative_to(target)
                staged_files.append(
                    ((Path(original_path) / relative).as_posix(), source)
                )
    path_map = {}
    for index, (original, source) in enumerate(staged_files):
        destination = link_root / f"s{index}" / Path(original).name
        destination.parent.mkdir()
        shutil.copyfile(source, destination)
        path_map[destination.relative_to(link_root).as_posix()] = original
    link_scans.append((link_root, path_map))


def load_baseline(data):
    if data is None:
        return {}
    document = json.loads(data)
    return {
        (path, item["hashed_secret"], item["type"])
        for path, items in document["results"].items()
        for item in items
    }


worktree_baseline = load_baseline(
    (root / ".secrets.baseline").read_text(encoding="utf-8")
    if (root / ".secrets.baseline").is_file()
    else None
)
index_baseline_record = next(
    (item for item in index_records if item[3] == b".secrets.baseline" and item[2] == b"0"),
    None,
)
index_baseline = load_baseline(
    git_bytes("cat-file", "blob", index_baseline_record[1].decode()).decode("utf-8")
    if index_baseline_record
    else None
)

findings = []


def scan(label, cwd, paths, baseline, path_map=None):
    if not paths:
        return
    command = [
        "uvx", "--python", "3.12", "--from", "detect-secrets==1.5.0",
        "detect-secrets", "scan", "--no-verify", "--", *paths,
    ]
    completed = subprocess.run(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if completed.returncode:
        print(f"密钥扫描执行失败（detect-secrets 退出码 {completed.returncode}）", file=sys.stderr)
        sys.exit(completed.returncode)
    results = json.loads(completed.stdout)["results"]
    for scanned_path, items in results.items():
        original_path = (path_map or {}).get(scanned_path, scanned_path)
        for item in items:
            identity = (original_path, item["hashed_secret"], item["type"])
            if identity not in baseline:
                findings.append((label, original_path, item["line_number"], item["type"]))


scan("工作区", root, sorted(regular_worktree), worktree_baseline)
scan("索引", index_root, sorted(index_paths), index_baseline)
for link_root, path_map in link_scans:
    scan("工作区", link_root, sorted(path_map), worktree_baseline, path_map)

for label, path, line, kind in sorted(set(findings)):
    print(f"{label}密钥疑点：{path}:{line} ({kind})")
sys.exit(1 if findings else 0)
PY
