import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app


@pytest.mark.parametrize("empty_val", ["", "   "])
def test_public_base_url_missing_refuses_startup(monkeypatch, empty_val):
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", empty_val)
    with pytest.raises(RuntimeError, match="PUBLIC-BASE-URL-MISSING"):
        with TestClient(app, raise_server_exceptions=False) as client:
            client.get("/")


@pytest.mark.parametrize(
    "configured", ["https://api.example.com", "auto", "AUTO"]
)
def test_public_base_url_startup_ok_when_configured(monkeypatch, configured):
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", configured)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/")
        assert resp.status_code == 200
        assert resp.json().get("status") == "running"
