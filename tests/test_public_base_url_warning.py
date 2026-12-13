"""#85：PUBLIC_BASE_URL 强校验——留空拒启、auto 哨兵推导、非法格式在 Settings 拦截。

失败可见性锁定（卡面）：new PUBLIC-BASE-URL-MISSING in app/main.py；
locked-by 本测试文件。
"""

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.main import app


@pytest.mark.parametrize("empty_val", ["", "   "])
def test_public_base_url_missing_refuses_startup(monkeypatch, empty_val):
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", empty_val)
    with pytest.raises(RuntimeError, match="PUBLIC-BASE-URL-MISSING"):
        with TestClient(app, raise_server_exceptions=True) as client:
            client.get("/")


def test_public_base_url_auto_allows_startup_and_derives_from_host(monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "auto")
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/")
        assert resp.status_code == 200
        assert resp.json().get("status") == "running"


def test_public_base_url_explicit_allows_startup(monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://api.example.com")
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/")
        assert resp.status_code == 200


@pytest.mark.parametrize(
    "bad",
    [
        "not-a-url",
        "https://media.example.org/path",
        "https://media.example.org?q=1",
        "https://media.example.org?",
        "https://media.example.org#",
        "https://media.example.org#frag",
        "ftp://media.example.org",
        "https://media.example.org:badport",
        "https://media.example.org:",
        "https://media.example.org:99999",
        "http://@example.com",
        "http://user:@example.com",
        "http://user:pass@example.com",
        "https://exa mple.org",
        "https://-bad.org",
        "https://bad-.org",
        "https://a..b",
        "https://" + "a" * 64 + ".org",
        "https://ho_st.org",
        "https://[not-an-ip]",
    ],
)
def test_public_base_url_invalid_rejected_by_validator(bad):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, PUBLIC_BASE_URL=bad)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("", ""),
        ("auto", "auto"),
        ("AUTO", "auto"),
        (" https://media.example.org/ ", "https://media.example.org"),
        ("http://media.example.org:8206", "http://media.example.org:8206"),
        ("https://media.example.org/", "https://media.example.org"),
        ("http://[2001:db8::1]:8206", "http://[2001:db8::1]:8206"),
        ("http://[2001:DB8::1]", "http://[2001:db8::1]"),
        ("https://EXAMPLE.org", "https://example.org"),
    ],
)
def test_public_base_url_validator_normalizes(raw, expected):
    loaded = Settings(_env_file=None, PUBLIC_BASE_URL=raw)
    assert loaded.PUBLIC_BASE_URL == expected


def test_settings_pure_construction_without_env_still_works():
    """纯单元构造不依赖 .env（拒启在 lifespan，不在 Settings 构造期）。"""
    loaded = Settings(_env_file=None)
    assert loaded.PUBLIC_BASE_URL == loaded.PUBLIC_BASE_URL  # 不抛保存活
