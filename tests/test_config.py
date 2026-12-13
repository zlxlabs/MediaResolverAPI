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
