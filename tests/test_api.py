"""Граничные случаи API: пустой/длинный запрос, спецсимволы, повторный сбор, недоступные источники."""
import pytest
from fastapi.testclient import TestClient

from app import db, main, pipeline


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.sqlite3")
    with TestClient(main.app) as c:
        yield c


def test_validation(client):
    assert client.post("/api/search", json={"category": ""}).status_code == 422
    assert client.post("/api/search", json={"category": "м" * 81}).status_code == 422
    assert client.put("/api/suppliers/x/note", json={"stage": "bogus"}).status_code == 400
    assert client.get("/api/jobs/999").status_code == 404


def test_special_chars_and_sources_down(client, monkeypatch):
    async def offline(*a, **k):
        return None
    monkeypatch.setattr(pipeline.Fetcher, "get", offline)   # все источники недоступны
    r = client.post("/api/search", json={"category": "<script>alert(1)</script> & «мука»", "city": "Несуществующий"})
    job = client.get(f"/api/jobs/{r.json()['job_id']}").json()
    assert job["status"] == "done" and job["found"] == 0
    assert any("недоступен" in m for m in job["log"])


def test_repeat_collection_keeps_notes_and_queries(client):
    sid = "pc-28026"
    client.put(f"/api/suppliers/{sid}/note", json={"stage": "waiting", "note": "ждём КП"})
    base = {"id": sid, "name": "Мукомолофф", "inn": "501209247365", "phones": ["+7"], "products": ["Мука"]}
    db.upsert_many([{**base, "found_by": ["мука"]}])
    db.upsert_many([{**base, "found_by": ["мука в/с"]}])
    s = {x["id"]: x for x in client.get("/api/suppliers").json()["suppliers"]}[sid]
    assert s["note"] == "ждём КП" and s["stage"] == "waiting" and s["found_by"] == ["мука", "мука в/с"]


def test_csv_export(client):
    r = client.get("/api/export.csv")
    assert r.status_code == 200 and r.text.startswith("﻿name;")


def test_job_remembers_its_results(client, monkeypatch):
    async def fake_run(category, city="", max_links=12, progress=lambda m: None, fetcher=None):
        return [{"id": "pc-prod-1", "name": "Тест", "inn": "7743084941", "products": ["Мука"], "found_by": [category]}]
    monkeypatch.setattr(pipeline, "run", fake_run)
    job_id = client.post("/api/search", json={"category": "мука"}).json()["job_id"]
    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["result_ids"] == ["pc-prod-1"]
    assert client.get("/api/jobs").json()["jobs"][0]["id"] == job_id


def test_fetcher_retries_transient_errors():
    import asyncio
    import httpx
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(503) if calls["n"] < 3 else httpx.Response(200, text="<html>ok</html>",
                                                                             headers={"content-type": "text/html"})
    pipeline.REQUEST_DELAY = 0
    f = pipeline.Fetcher(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert asyncio.run(f.get("https://example.ru/")) == "<html>ok</html>"
