"""Security contract regression tests."""

from __future__ import annotations

import fnmatch
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _git(repo, *args, check=True):
    return subprocess.run(
        ["git", *args], cwd=repo, check=check, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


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


def test_baseline_is_bounded_json():
    raw = (ROOT / ".secrets.baseline").read_bytes()
    document = json.loads(raw)
    assert isinstance(document["results"], dict)
    assert raw.endswith(b"\n")
    assert len(raw) < 1024 * 1024
    assert max(map(len, raw.splitlines()), default=0) < 500_000


def test_sanitized_fixtures_are_valid_json():
    for path in [
        "instagram/v3_get_post_info.json", "douyin/app_v3.json", "douyin/hybrid.json",
        "douyin/web_v1.json", "douyin/web_v2.json",
    ]:
        json.loads((ROOT / "tests" / "fixtures" / path).read_text(encoding="utf-8"))


def test_centralized_gate_v2_secret_scan_contract():
    """Secret scanning is enforced centrally by zlxlabs/gate@v2 preflight on PRs."""
    import json as _json
    import re as _re

    gate_lines = [
        line.split("#", 1)[0].rstrip()
        for line in (ROOT / ".github" / "workflows" / "gate.yml").read_text(encoding="utf-8").splitlines()
    ]
    assert any(_re.match(r"^\s+pull_request\s*:", l) for l in gate_lines)
    assert any(
        _re.match(r"^\s+uses:\s*zlxlabs/gate/\.github/workflows/gate-v2\.yml@v2\s*$", l)
        for l in gate_lines
    )
    baseline_raw = (ROOT / ".secrets.baseline").read_bytes()
    assert 0 < len(baseline_raw) < 1024 * 1024
    assert baseline_raw.endswith(b"\n")
    baseline = _json.loads(baseline_raw.decode("utf-8"))
    assert isinstance(baseline.get("results"), dict)
    assert isinstance(baseline.get("plugins_used"), list) and len(baseline["plugins_used"]) > 0
    assert isinstance(baseline.get("filters_used"), list) and len(baseline["filters_used"]) > 0
    for entries in baseline["results"].values():
        assert isinstance(entries, list)
        for entry in entries:
            assert _re.fullmatch(r"[0-9a-f]{40}", entry["hashed_secret"])
