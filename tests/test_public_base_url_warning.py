import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app


@pytest.mark.parametrize("empty_val", ["", "   "])
def test_public_base_url_empty_rejected_and_auto_starts(monkeypatch, tmp_path, empty_val):
    monkeypatch.setattr(settings, "LOG_FILE_PATH", str(tmp_path))
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", empty_val)

    with pytest.raises(RuntimeError, match="PUBLIC-BASE-URL-MISSING"):
        with TestClient(app) as client:
            client.get("/")

    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "auto")
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/")
        assert resp.status_code == 200
        assert resp.json().get("status") == "running"


def test_public_base_url_no_warning_when_set(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "LOG_FILE_PATH", str(tmp_path))
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://api.example.com")

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/")
        assert resp.status_code == 200

    log_files = list(tmp_path.glob("app_*.log"))
    assert len(log_files) == 1, f"Expected 1 app log file, found {len(log_files)}"
    content = log_files[0].read_text(encoding="utf-8")
    assert "PUBLIC-BASE-URL-MISSING" not in content
    assert "PUBLIC_BASE_URL 未设置" not in content
