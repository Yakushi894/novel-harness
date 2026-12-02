"""DNS リバインディング対策の Host 許可（#28）。

UI_TOKEN が空（既定）のときだけ、Host が IP・localhost・ドット無しの名前・
.local・UI_ALLOWED_HOSTS のどれかである場合に通す。TestClient は with なし。
"""
import main
import pytest
from fastapi.testclient import TestClient

client = TestClient(main.app)


@pytest.mark.parametrize("host", [
    "192.168.1.10:18080", "127.0.0.1", "[::1]:18080", "localhost:18080",
    "nas:18080", "diskstation.local", "testserver",
])
def test_allowed_hosts_without_token(monkeypatch, host):
    monkeypatch.setattr(main, "UI_TOKEN", "")
    r = client.get("/settings", headers={"host": host})
    assert r.status_code == 200


@pytest.mark.parametrize("host", ["evil.example.com", "rebind.attacker.net:18080"])
def test_rejects_public_names_without_token(monkeypatch, host):
    monkeypatch.setattr(main, "UI_TOKEN", "")
    r = client.get("/settings", headers={"host": host})
    assert r.status_code == 403
    r = client.post("/settings", headers={"host": host}, data={})
    assert r.status_code == 403


def test_allowlist_env(monkeypatch):
    monkeypatch.setattr(main, "UI_TOKEN", "")
    monkeypatch.setattr(main, "ALLOWED_HOSTS", {"nas.tailnet-abc.ts.net"})
    r = client.get("/settings", headers={"host": "nas.tailnet-abc.ts.net:18080"})
    assert r.status_code == 200


def test_health_is_exempt(monkeypatch):
    monkeypatch.setattr(main, "UI_TOKEN", "")
    r = client.get("/health", headers={"host": "evil.example.com"})
    assert r.status_code in (200, 503)  # 403 にはしない（ワーカー未起動なら 503）


def test_no_host_check_when_token_set(monkeypatch):
    monkeypatch.setattr(main, "UI_TOKEN", "test-secret")
    r = client.get("/login", headers={"host": "nas.example.com"})
    assert r.status_code == 200
