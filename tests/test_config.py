"""Settings 兼容历史已移除的环境变量，不因旧键残留报错且不暴露对应属性。"""

import pytest
from pydantic import ValidationError

from app.core.config import Settings

REMOVED_LEGACY_KEYS = {
    "TIKHUB_RATE_LIMIT": "10",
    "COBALT_ENABLED": "true",
    "COBALT_TIMEOUT_SECONDS": "60",
    "TIKTOK_FALLBACK_REGIONS": "SA,US,JP",
    "HOST": "0.0.0.0",
    "PORT": "8000",
}


def test_settings_ignores_removed_legacy_keys(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(f"{key}={val}" for key, val in REMOVED_LEGACY_KEYS.items()) + "\n",
        encoding="utf-8",
    )
    for key, val in REMOVED_LEGACY_KEYS.items():
        monkeypatch.setenv(key, val)

    loaded = Settings(_env_file=env_file)

    for key in REMOVED_LEGACY_KEYS:
        assert not hasattr(loaded, key)


@pytest.mark.parametrize(
    "field_name",
    [
        "USAGE_LOG_RETENTION_DAYS",
        "CACHE_TTL_HOURS",
        "SPACE_CACHE_TTL_HOURS",
        "MAX_CONCURRENT_STREAMS",
    ],
)
@pytest.mark.parametrize("bad_value", [0, -1])
def test_positive_int_settings_reject_non_positive_values(field_name, bad_value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{field_name: bad_value})


@pytest.mark.parametrize(
    "bad_value",
    [
        "http://12345",
        "http://@example.com",
        "http://user:@example.com",
        "http://user:pass@example.com",
        "http://example.com?",
        "http://example.com#",
        "http://example.com?x=1",
        "http://example.com#frag",
        "http://example.com:",
        "http://bad host:8080",
        "ftp://example.com",
        "http://example.com/path",
        "http://example.com:0",
        "http://example.com:99999",
        "http://foo.123",
        "http://1.2.3.4.5",
        "http://-bad.example.com",
        "http://bad-.example.com",
        "https://exa mple.com",
        "http://example.com../",
    ],
)
def test_public_base_url_rejects_illegal_authority(bad_value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, PUBLIC_BASE_URL=bad_value)


@pytest.mark.parametrize(
    "raw_value,expected",
    [
        (None, ""),
        ("   ", ""),
        ("AUTO", "auto"),
        ("Auto", "auto"),
        ("https://[::1]:8443/", "https://[::1]:8443"),
        ("http://127.0.0.1:8080/", "http://127.0.0.1:8080"),
        ("HTTPS://Media.Example.Org/", "https://media.example.org"),
        ("http://localhost:8000/", "http://localhost:8000"),
        ("https://example.com./", "https://example.com."),
        ("http://1-2:8000/", "http://1-2:8000"),
        ("http://media.1-2/", "http://media.1-2"),
        ("http://example.com:08080", "http://example.com:8080"),
        ("https://[::1]:08080/", "https://[::1]:8080"),
    ],
)
def test_public_base_url_normalizes_valid_values(raw_value, expected):
    loaded = Settings(_env_file=None, PUBLIC_BASE_URL=raw_value)
    assert loaded.PUBLIC_BASE_URL == expected


def test_positive_int_settings_accept_minimum_one():
    loaded = Settings(
        _env_file=None,
        USAGE_LOG_RETENTION_DAYS=1,
        CACHE_TTL_HOURS=1,
        SPACE_CACHE_TTL_HOURS=1,
        MAX_CONCURRENT_STREAMS=1,
    )
    assert loaded.USAGE_LOG_RETENTION_DAYS == 1
    assert loaded.CACHE_TTL_HOURS == 1
    assert loaded.SPACE_CACHE_TTL_HOURS == 1
    assert loaded.MAX_CONCURRENT_STREAMS == 1
