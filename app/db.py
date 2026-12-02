"""SQLite-хранилище: поставщики (JSON), рабочий статус и заметки закупщика, задачи поиска."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from . import categories, scoring

DB_PATH = Path(os.getenv("DB_PATH", Path(__file__).resolve().parent.parent / "data.sqlite3"))
SEED_PATH = Path(__file__).resolve().parent.parent / "static" / "data" / "suppliers.json"

SCHEMA = """
CREATE TABLE IF NOT EXISTS suppliers (id TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at REAL);
CREATE TABLE IF NOT EXISTS notes (
    supplier_id TEXT PRIMARY KEY, stage TEXT DEFAULT 'new', note TEXT DEFAULT '', updated_at REAL
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT, city TEXT, status TEXT,
    log TEXT DEFAULT '[]', found INTEGER DEFAULT 0, created_at REAL
);
"""


@contextmanager
def conn():
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init(seed: bool = True) -> None:
    with conn() as c:
        c.executescript(SCHEMA)
        cols = [r["name"] for r in c.execute("PRAGMA table_info(jobs)")]
        if "result_ids" not in cols:  # миграция базы предыдущей версии
            c.execute("ALTER TABLE jobs ADD COLUMN result_ids TEXT DEFAULT '[]'")
        # сбор выполняется в процессе сервера: после перезапуска «висящие» задачи честно помечаем прерванными
        c.execute("UPDATE jobs SET status='error', log=json_insert(log, '$[#]', 'Прервано: сервер был перезапущен') "
                  "WHERE status='running'")
        empty = c.execute("SELECT COUNT(*) FROM suppliers").fetchone()[0] == 0
    if seed and empty and SEED_PATH.exists():
        upsert_many(json.loads(SEED_PATH.read_text("utf-8"))["suppliers"])
    _migrate_categories()


def _migrate_categories() -> None:
    """Старые версии записывали текст запроса («гречка») в категории — переводим в справочник."""
    with conn() as c:
        for row in c.execute("SELECT id, data FROM suppliers").fetchall():
            d = json.loads(row["data"])
            if any(cat not in categories.ALL for cat in d.get("categories") or []) or not d.get("categories"):
                d = categories.normalize(d)
                c.execute("UPDATE suppliers SET data=? WHERE id=?", (json.dumps(d, ensure_ascii=False), row["id"]))


def upsert_many(items: list[dict]) -> list[str]:
    """Сохраняет поставщиков, возвращает их итоговые id (с учётом слияния по ИНН)."""
    ids: list[str] = []
    with conn() as c:
        for s in items:
            # Повторный сбор не плодит дубли: тот же ИНН или тот же сайт — та же запись
            # (заметки закупщика сохраняются, пустые поля дополняются, а не затираются)
            row = None
            if s.get("inn"):
                row = c.execute("SELECT id, data FROM suppliers WHERE json_extract(data, '$.inn') = ? AND id != ?",
                                (s["inn"], s["id"])).fetchone()
            host = _host(s.get("website"))
            if not row and host:
                for r in c.execute("SELECT id, data FROM suppliers WHERE id != ?", (s["id"],)):
                    if _host(json.loads(r["data"]).get("website")) == host:
                        row = r
                        break
            if row:
                old = json.loads(row["data"])
                s = {**s, **{k: v for k, v in old.items() if v not in (None, "", [], {}) and not s.get(k)},
                     "id": row["id"]}
                if str(s.get("found_via", "")) == "web" or s.get("name") == host:
                    # результат с сайта не перезаписывает реквизиты карточки каталога, только дополняет контакты
                    for k in ("name", "legal_name", "inn", "city", "region", "status", "source_url", "registered"):
                        if old.get(k):
                            s[k] = old[k]
                    for k in ("phones", "emails"):
                        s[k] = list(dict.fromkeys((old.get(k) or []) + (s.get(k) or [])))[:4]
                    s["warnings"] = [w for w in s.get("warnings", []) if not w.startswith("Найден через поисковик")]
            old = c.execute("SELECT data FROM suppliers WHERE id = ?", (s["id"],)).fetchone()
            if old:  # повторный сбор: запросы, по которым находили поставщика, накапливаются
                prev = json.loads(old["data"]).get("found_by") or []
                s = {**s, "found_by": list(dict.fromkeys(prev + (s.get("found_by") or [])))}
            s = scoring.apply(categories.normalize(s))
            c.execute(
                "INSERT INTO suppliers(id, data, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                (s["id"], json.dumps(s, ensure_ascii=False), time.time()),
            )
            ids.append(s["id"])
    return ids


def _host(url) -> str:
    from urllib.parse import urlparse
    return urlparse(url or "").netloc.lower().replace("www.", "")


def list_suppliers() -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT s.data, n.stage, n.note FROM suppliers s LEFT JOIN notes n ON n.supplier_id = s.id"
        ).fetchall()
    out = []
    for r in rows:
        d = json.loads(r["data"])
        d["stage"], d["note"] = r["stage"] or "new", r["note"] or ""
        out.append(d)
    return out


def save_note(supplier_id: str, stage: str, note: str) -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO notes(supplier_id, stage, note, updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(supplier_id) DO UPDATE SET stage=excluded.stage, note=excluded.note, updated_at=excluded.updated_at",
            (supplier_id, stage, note, time.time()),
        )


def create_job(category: str, city: str) -> int:
    with conn() as c:
        cur = c.execute("INSERT INTO jobs(category, city, status, created_at) VALUES(?,?,?,?)",
                        (category, city, "running", time.time()))
        return cur.lastrowid


def update_job(job_id: int, status: str | None = None, message: str | None = None, found: int | None = None,
               result_ids: list | None = None):
    with conn() as c:
        row = c.execute("SELECT log FROM jobs WHERE id=?", (job_id,)).fetchone()
        log = json.loads(row["log"]) if row else []
        if message:
            log.append(message)
        c.execute("UPDATE jobs SET status=COALESCE(?, status), log=?, found=COALESCE(?, found), "
                  "result_ids=COALESCE(?, result_ids) WHERE id=?",
                  (status, json.dumps(log, ensure_ascii=False), found,
                   json.dumps(result_ids) if result_ids is not None else None, job_id))


def list_jobs(limit: int = 10) -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT id, category, city, status, found, created_at FROM jobs ORDER BY id DESC LIMIT ?",
                         (limit,)).fetchall()
    return [dict(r) for r in rows]


def get_job(job_id: int) -> dict | None:
    with conn() as c:
        row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["log"] = json.loads(d["log"])
    d["result_ids"] = json.loads(d.get("result_ids") or "[]")
    return d
