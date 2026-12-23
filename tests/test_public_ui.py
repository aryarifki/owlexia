"""Test tampilan publik (static assets, branding, UI publik) dan proteksi ingest."""
from __future__ import annotations

from fastapi.testclient import TestClient
from api import app

client = TestClient(app)


def test_static_assets_dan_halaman_utama():
    root = client.get("/")
    assert root.status_code == 200
    html = root.text
    assert "Owlexia" in html
    assert "ADIL AI" not in html
    assert "Ingest UU Baru" not in html
    assert "Skenario Kasus Uji" not in html
    assert "scenario-launcher-bar" not in html
    assert "ingestModal" not in html

    css = client.get("/static/style.css")
    assert css.status_code == 200
    assert "text/css" in css.headers.get("content-type", "")
    assert len(css.text) > 1000

    js = client.get("/static/app.js")
    assert js.status_code == 200
    assert "javascript" in js.headers.get("content-type", "")
    assert len(js.text) > 1000


def test_endpoint_ingest_menolak_tanpa_kredensial(monkeypatch):
    monkeypatch.delenv("OWLEXIA_INGEST_TOKEN", raising=False)
    resp = client.post("/api/ingest", json={"detail_url": "https://peraturan.go.id/id/uu-no-3-tahun-2026"})
    assert resp.status_code == 403

    monkeypatch.setenv("OWLEXIA_INGEST_TOKEN", "token-uji-rahasia")
    resp = client.post("/api/ingest", json={"detail_url": "https://peraturan.go.id/id/uu-no-3-tahun-2026"})
    assert resp.status_code == 401
    resp = client.post(
        "/api/ingest",
        json={"detail_url": "https://peraturan.go.id/id/uu-no-3-tahun-2026"},
        headers={"X-Admin-Token": "salah"},
    )
    assert resp.status_code == 401
