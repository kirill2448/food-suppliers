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


def test_site_result_merges_into_catalog_card(client):
    n = len(client.get("/api/suppliers").json()["suppliers"])
    db.upsert_many([{"id": "web-mukomoloff.ru", "name": "mukomoloff.ru", "website": "https://mukomoloff.ru",
                     "phones": [], "emails": ["x@mukomoloff.ru"], "found_by": ["мука"]}])
    rows = {s["id"]: s for s in client.get("/api/suppliers").json()["suppliers"]}
    assert len(rows) == n and rows["pc-28026"]["name"] == "Мукомолофф" and "мука" in rows["pc-28026"]["found_by"]


def test_query_sanitizing(client):
    assert client.post("/api/search", json={"category": "   "}).status_code == 422
    assert client.post("/api/search", json={"category": "<b></b> & %"}).status_code == 422
    from app.main import _clean
    assert _clean('мука <script>alert(1)</script> & "в/с"') == "мука alert 1 в/с"
    assert pipeline.plural(1, "карточка", "карточки", "карточек") == "1 карточка"
    assert pipeline.plural(12, "карточка", "карточки", "карточек") == "12 карточек"
    assert pipeline.plural(23, "карточка", "карточки", "карточек") == "23 карточки"


def test_interrupted_jobs_marked_on_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "r.sqlite3")
    db.init(seed=False)
    job = db.create_job("мука", "")
    db.init(seed=False)  # «перезапуск»
    j = db.get_job(job)
    assert j["status"] == "error" and "перезапущен" in j["log"][-1]
