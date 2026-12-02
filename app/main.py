"""HTTP API + раздача интерфейса.

Запуск: uvicorn app.main:app --reload  →  http://localhost:8000
"""
from __future__ import annotations

import csv
import logging
import os
import re
import io
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from . import categories, db, pipeline

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")

STATIC = Path(__file__).resolve().parent.parent / "static"
STAGES = {"new", "contacted", "waiting", "selected", "rejected"}

@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init(seed=True)
    yield


app = FastAPI(title="Поиск поставщиков продуктов питания", version="1.0", lifespan=lifespan)


def _clean(text: str) -> str:
    """Убираем HTML и служебные символы: «мука <b>в/с</b> & %» → «мука в/с»."""
    text = re.sub(r"<[^>]*>", " ", text or "")
    text = re.sub(r"[^\w\s\-/.,«»]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


class SearchRequest(BaseModel):
    category: str = Field(..., min_length=2, max_length=80, examples=["мука"])
    city: str = Field("", max_length=60, examples=["Москва"])
    max_links: int = Field(12, ge=1, le=40)

    @field_validator("category", "city")
    @classmethod
    def clean(cls, v: str, info):
        v = _clean(v)
        if info.field_name == "category" and len(v) < 2:
            raise ValueError("запрос должен содержать хотя бы 2 буквы или цифры")
        return v


class NoteRequest(BaseModel):
    stage: str = "new"
    note: str = Field("", max_length=4000)


@app.get("/api/health")
def health():
    return {"ok": True, "mode": "api"}


@app.get("/api/suppliers")
def suppliers():
    return {"suppliers": db.list_suppliers(), "categories": categories.ALL}


@app.put("/api/suppliers/{supplier_id}/note")
def put_note(supplier_id: str, body: NoteRequest):
    if body.stage not in STAGES:
        raise HTTPException(400, f"stage must be one of {sorted(STAGES)}")
    db.save_note(supplier_id, body.stage, body.note)
    return {"ok": True}


async def _run_job(job_id: int, req: SearchRequest):
    try:
        found = await pipeline.run(req.category, req.city, req.max_links,
                                   progress=lambda m: db.update_job(job_id, message=m))
        ids = db.upsert_many(found)
        db.update_job(job_id, status="done", found=len(found), result_ids=ids)
    except Exception as e:  # noqa: BLE001 — показываем пользователю причину
        db.update_job(job_id, status="error", message=f"Ошибка: {e}")


@app.post("/api/search")
async def start_search(req: SearchRequest, bg: BackgroundTasks):
    job_id = db.create_job(req.category, req.city)
    bg.add_task(_run_job, job_id, req)
    return {"job_id": job_id}


@app.get("/api/jobs")
def jobs():
    """История сборов — чтобы вернуться к результатам прошлых поисков."""
    return {"jobs": db.list_jobs()}


@app.get("/api/jobs/{job_id}")
def job(job_id: int):
    j = db.get_job(job_id)
    if not j:
        raise HTTPException(404)
    return j


@app.get("/api/export.csv")
def export_csv():
    cols = ["name", "legal_name", "inn", "status", "city", "region", "categories", "phones", "emails",
            "website", "price_text", "moq_text", "certificates_text", "delivery_text", "score", "stage",
            "note", "source_url"]
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(cols)
    for s in sorted(db.list_suppliers(), key=lambda x: -x.get("score", 0)):
        w.writerow(["; ".join(v) if isinstance(v := s.get(c, ""), list) else v for c in cols])
    data = "﻿" + buf.getvalue()  # BOM — чтобы Excel открыл кириллицу
    return StreamingResponse(iter([data]), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=suppliers.csv"})


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/", StaticFiles(directory=STATIC), name="static")
