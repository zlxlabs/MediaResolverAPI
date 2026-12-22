import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCAN_SCRIPT = ROOT / "scripts" / "secret_scan.sh"
SYNTHETIC_SECRET = "test-key-123"
OTHER_SYNTHETIC_SECRET = "test-fsm-766"


def _git(repo, *args, check=True):
    return subprocess.run(
        ["git", *args], cwd=repo, check=check, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


def _write_secret(path, secret=SYNTHETIC_SECRET):
    path.write_text(f'settings.API_KEY = "{secret}"\n', encoding="utf-8")


def _nested_yaml_secret():
    # Split the keyword so this source file is not itself a detect-secrets hit.
    return "auth:\n  " + "pass" + "word: " + SYNTHETIC_SECRET + "\n"


def _baseline(*entries):
    return json.dumps({
        "version": "1.5.0",
        "results": {
            path: [{
                "type": "Secret Keyword",
                "hashed_secret": hashlib.sha1(secret.encode()).hexdigest(),
                "line_number": 1,
            }]
            for path, secret in entries
        },
    }, indent=2) + "\n"


def _make_repo(path):
    path.mkdir()
    (path / "scripts").mkdir()
    shutil.copy2(SCAN_SCRIPT, path / "scripts" / "secret_scan.sh")
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "security-tests@example.invalid")
    _git(path, "config", "user.name", "Security Tests")
    (path / "README.md").write_text("safe fixture repository\n", encoding="utf-8")
    _git(path, "add", "README.md", "scripts/secret_scan.sh")
    _git(path, "commit", "-qm", "initial")
    return path


def _scan(repo):
    env = os.environ.copy()
    env["PATH"] = f"{Path.home() / '.local' / 'bin'}:{env['PATH']}"
    return subprocess.run(
        ["bash", "scripts/secret_scan.sh"], cwd=repo, env=env,
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
    )


def _assert_no_secret_echo(result, *secrets):
    assert all(secret not in result.stdout + result.stderr for secret in secrets)


def test_threat_model_is_bounded_and_covers_required_boundaries():
    raw = (ROOT / "THREAT-MODEL.md").read_bytes()
    text = raw.decode("utf-8")

    assert len(raw) <= 2048
    for phrase in ("边界", "资产", "输入", "SSRF", "凭据", "内网", "业务风险"):
        assert phrase in text


def test_security_review_paths_are_a_complete_disjoint_partition():
    patterns = [
        line for line in (ROOT / ".gate" / "security-review-paths")
        .read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    ]
    tracked = _git(ROOT, "ls-files", "-z").stdout.rstrip("\0").split("\0")
    exempt_prefixes = ("docs/", "tests/", "retro/")
    required = [path for path in tracked if not path.startswith(exempt_prefixes)]

    matches = {
        path: [pattern for pattern in patterns if fnmatch.fnmatchcase(path, pattern)]
        for path in tracked
    }
    assert all(len(matches[path]) == 1 for path in required)
    assert all(not matches[path] for path in tracked if path not in required)
    assert all(any(fnmatch.fnmatchcase(path, pattern) for path in tracked) for pattern in patterns)


def test_dockerignore_denies_by_default_and_reasserts_sensitive_exclusions():
    rules = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    required_allows = {"!pyproject.toml", "!README.md", "!app/", "!app/**"}
    required_exclusions = {
        ".env*", "**/.env*", "*.key", "*.pem", "*.tar*", "*.zip", "*.gz",
        "*.tgz", "*.7z", "*.rar", "*.bak", "*.db", "*.sqlite*",
    }

    required_exclusions |= {f"**/{rule}" for rule in required_exclusions if not rule.startswith("**/")}
    assert rules[0] == "*"
    last_allow = max(index for index, rule in enumerate(rules) if rule.startswith("!"))
    assert required_allows <= set(rules[:last_allow + 1])
    assert required_exclusions <= set(rules[last_allow + 1:])
    dockerfile = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert not re.search(r"(?m)^COPY\s+\.\s+\.\s*$", dockerfile)
    assert "COPY pyproject.toml README.md ./" in dockerfile
    assert "COPY app/ app/" in dockerfile


def test_baseline_is_bounded_json_and_lint_runs_secret_scan():
    raw = (ROOT / ".secrets.baseline").read_bytes()
    document = json.loads(raw)
    assert isinstance(document["results"], dict)
    assert raw.endswith(b"\n")
    assert len(raw) < 1024 * 1024
    assert max(map(len, raw.splitlines()), default=0) < 500_000
    assert os.access(SCAN_SCRIPT, os.X_OK)

    dry_run = subprocess.run(
        ["make", "-n", "lint"], cwd=ROOT, check=True,
        text=True, stdout=subprocess.PIPE,
    )
    assert "bash scripts/secret_scan.sh" in dry_run.stdout


def test_scan_reports_tracked_and_untracked_but_not_ignored_files(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    _write_secret(repo / "tracked.py")
    _git(repo, "add", "tracked.py")
    _git(repo, "commit", "-qm", "tracked input")

    result = _scan(repo)
    assert result.returncode == 1
    assert "工作区密钥疑点：tracked.py:1 (Secret Keyword)" in result.stdout
    assert "索引密钥疑点：tracked.py:1 (Secret Keyword)" in result.stdout
    _assert_no_secret_echo(result, SYNTHETIC_SECRET)

    (repo / "tracked.py").write_text("safe = True\n", encoding="utf-8")
    _git(repo, "add", "tracked.py")
    _write_secret(repo / "untracked.py")
    _write_secret(repo / "ignored.py")
    (repo / ".gitignore").write_text("ignored.py\n", encoding="utf-8")

    result = _scan(repo)
    assert result.returncode == 1
    assert "工作区密钥疑点：untracked.py:1 (Secret Keyword)" in result.stdout
    assert "索引密钥疑点：untracked.py" not in result.stdout
    assert "ignored.py" not in result.stdout
    _assert_no_secret_echo(result, SYNTHETIC_SECRET)


def test_scan_applies_worktree_baseline_only_to_matching_secret(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    _write_secret(repo / "config.py")
    (repo / ".secrets.baseline").write_text(
        _baseline(("config.py", SYNTHETIC_SECRET)), encoding="utf-8"
    )
    _git(repo, "add", "config.py", ".secrets.baseline")

    allowed = _scan(repo)
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr
    _assert_no_secret_echo(allowed, SYNTHETIC_SECRET)

    _write_secret(repo / "config.py", OTHER_SYNTHETIC_SECRET)
    _git(repo, "add", "config.py")
    rejected = _scan(repo)
    assert rejected.returncode == 1
    assert "工作区密钥疑点：config.py:1" in rejected.stdout
    assert "索引密钥疑点：config.py:1" in rejected.stdout
    _assert_no_secret_echo(rejected, OTHER_SYNTHETIC_SECRET)


def test_scan_reads_staged_blob_independently_from_worktree(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    (repo / "config.py").write_text("safe = True\n", encoding="utf-8")
    _git(repo, "add", "config.py")
    _git(repo, "commit", "-qm", "safe config")

    _write_secret(repo / "config.py")
    unstaged = _scan(repo)
    assert unstaged.returncode == 1
    assert "工作区密钥疑点：config.py:1" in unstaged.stdout
    assert "索引密钥疑点：config.py" not in unstaged.stdout

    _git(repo, "add", "config.py")
    (repo / "config.py").write_text("safe = True\n", encoding="utf-8")
    staged = _scan(repo)
    assert staged.returncode == 1
    assert "工作区密钥疑点：config.py" not in staged.stdout
    assert "索引密钥疑点：config.py:1 (Secret Keyword)" in staged.stdout
    _assert_no_secret_echo(staged, SYNTHETIC_SECRET)


def test_index_uses_its_own_baseline_revision(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    _write_secret(repo / "config.py")
    _git(repo, "add", "config.py")
    (repo / ".secrets.baseline").write_text(
        _baseline(("config.py", SYNTHETIC_SECRET)), encoding="utf-8"
    )

    missing_index_baseline = _scan(repo)
    assert missing_index_baseline.returncode == 1
    assert "工作区密钥疑点：config.py" not in missing_index_baseline.stdout
    assert "索引密钥疑点：config.py:1" in missing_index_baseline.stdout

    _git(repo, "add", ".secrets.baseline")
    aligned = _scan(repo)
    assert aligned.returncode == 0, aligned.stdout + aligned.stderr
    _assert_no_secret_echo(aligned, SYNTHETIC_SECRET)


def test_real_merge_conflict_fails_before_scanning_file_contents(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    (repo / "config.py").write_text("base = True\n", encoding="utf-8")
    _git(repo, "add", "config.py")
    _git(repo, "commit", "-qm", "base")
    main_branch = _git(repo, "branch", "--show-current").stdout.strip()

    _git(repo, "checkout", "-qb", "other")
    (repo / "config.py").write_text("other = True\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "other")
    _git(repo, "checkout", "-q", main_branch)
    (repo / "config.py").write_text("main = True\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "main")
    merge = _git(repo, "merge", "other", check=False)
    assert merge.returncode != 0
    _write_secret(repo / "config.py")

    result = _scan(repo)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "config.py (stage 1)" in result.stderr
    assert "config.py (stage 2)" in result.stderr
    assert "config.py (stage 3)" in result.stderr
    _assert_no_secret_echo(result, SYNTHETIC_SECRET)


def test_sanitized_fixtures_are_valid_json():
    for path in [
        "instagram/v3_get_post_info.json", "douyin/app_v3.json", "douyin/hybrid.json",
        "douyin/web_v1.json", "douyin/web_v2.json",
    ]:
        json.loads((ROOT / "tests" / "fixtures" / path).read_text(encoding="utf-8"))


def test_nested_directory_symlink_target_is_scanned(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    outside = tmp_path / "outside"
    outside.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    _write_secret(target / "config.py")
    os.symlink(target, outside / "nested")
    os.symlink(outside, repo / "linked")
    _git(repo, "add", "linked")
    result = _scan(repo)
    assert result.returncode == 1
    assert "工作区密钥疑点：linked/nested/config.py:1 (Secret Keyword)" in result.stdout
    _assert_no_secret_echo(result, SYNTHETIC_SECRET)


def test_worktree_symlink_target_is_scanned_from_independent_path(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    outside = tmp_path / "outside.py"
    _write_secret(outside)
    os.symlink(outside, repo / "linked.py")
    _git(repo, "add", "linked.py")

    result = _scan(repo)
    assert result.returncode == 1
    assert "工作区密钥疑点：linked.py:1 (Secret Keyword)" in result.stdout
    assert "索引密钥疑点：linked.py" not in result.stdout
    _assert_no_secret_echo(result, SYNTHETIC_SECRET)


def test_unreadable_symlink_directory_is_not_silently_skipped(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root can read mode 000 directories")
    repo = _make_repo(tmp_path / "repo")
    target = tmp_path / "locked"
    target.mkdir()
    (target / "config.py").write_text("safe = True\n", encoding="utf-8")
    os.chmod(target, 0)
    try:
        os.symlink(target, repo / "linked")
        _git(repo, "add", "linked")
        result = _scan(repo)
    finally:
        os.chmod(target, 0o755)
    assert result.returncode != 0
    assert "无法读取目录" in result.stderr
    assert "密钥疑点" not in result.stdout


def test_symlink_materialization_keeps_basename_for_filename_filters(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    target = tmp_path / "target"
    for leaf in ("a", "b"):
        directory = target / leaf
        directory.mkdir(parents=True)
        (directory / "secrets.yaml").write_text(_nested_yaml_secret(), encoding="utf-8")
    os.symlink(target, repo / "linked")
    _git(repo, "add", "linked")

    result = _scan(repo)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "工作区密钥疑点：linked/a/secrets.yaml:2 (Secret Keyword)" in result.stdout
    assert "工作区密钥疑点：linked/b/secrets.yaml:2 (Secret Keyword)" in result.stdout
    _assert_no_secret_echo(result, SYNTHETIC_SECRET)


def test_file_symlink_keeps_basename_for_filename_filters(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    outside = tmp_path / "secrets.yaml"
    outside.write_text(_nested_yaml_secret(), encoding="utf-8")
    os.symlink(outside, repo / "linked.yaml")
    _git(repo, "add", "linked.yaml")

    result = _scan(repo)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "工作区密钥疑点：linked.yaml:2 (Secret Keyword)" in result.stdout
    _assert_no_secret_echo(result, SYNTHETIC_SECRET)
