"""Прозрачная оценка «с кем связаться в первую очередь».

Балл 0–100 складывается из четырёх блоков; каждый пункт виден пользователю,
поэтому решение можно объяснить руководителю, а не «верить алгоритму».
"""
from __future__ import annotations

from datetime import date
from typing import Optional

WEIGHTS = {
    "phone": 15, "email": 10, "website": 5,          # можно связаться
    "price": 15, "moq": 10, "delivery": 10,           # условия прозрачны
    "documents": 15,                                  # документы/стандарты
    "inn": 5, "age": 15,                              # надёжность
}


def years_since(iso: str, today: Optional[date] = None) -> Optional[float]:
    if not iso:
        return None
    try:
        y, m, d = (int(x) for x in iso.split("-"))
        return ((today or date.today()) - date(y, m, d)).days / 365.25
    except ValueError:
        return None


def score(s: dict, today: Optional[date] = None) -> tuple[int, list[dict]]:
    items: list[dict] = []

    def add(key: str, ok: bool, label: str, points: Optional[int] = None):
        pts = WEIGHTS[key] if points is None else points
        items.append({"key": key, "label": label, "points": pts if ok else 0, "max": WEIGHTS[key]})

    add("phone", bool(s.get("phones")), "Есть телефон")
    add("email", bool(s.get("emails")), "Есть email")
    add("website", bool(s.get("website")), "Есть сайт")
    add("price", s.get("price_from") is not None, "Указана цена")
    add("moq", bool(s.get("moq_text")) and "не указ" not in s.get("moq_text", "").lower(), "Указан мин. заказ")
    add("delivery", bool(s.get("delivery_text")), "Описаны условия доставки")
    add("documents", bool(s.get("has_documents")), "Упомянуты сертификаты / ГОСТ / декларации")
    add("inn", bool(s.get("inn")), "Указан ИНН")

    yrs = years_since(s.get("registered", ""), today)
    age_pts = 15 if yrs and yrs >= 10 else 10 if yrs and yrs >= 5 else 5 if yrs and yrs >= 2 else 0
    label = f"На рынке ~{int(yrs)} лет" if yrs is not None else "Возраст компании неизвестен"
    add("age", age_pts > 0, label, age_pts)

    total = sum(i["points"] for i in items)
    if s.get("status") == "liquidated":
        items.append({"key": "status", "label": "Компания ликвидирована — не рекомендуется", "points": -total, "max": 0})
        total = 0
    return total, items


def apply(s: dict, today: Optional[date] = None) -> dict:
    total, items = score(s, today)
    return {**s, "score": total, "score_breakdown": items}
