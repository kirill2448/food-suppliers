"""Извлечение структурированных полей из «сырого» текста страницы.

Функции работают с обычным текстом (после удаления HTML-разметки), поэтому
не зависят от вёрстки конкретного сайта и не ломаются при смене CSS-классов.
"""
from __future__ import annotations

import re
from typing import Optional

PHONE_RE = re.compile(
    r"(?:(?:\+7|8)[\s\-(]*\d{3}[\s\-)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2})"
)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
INN_RE = re.compile(r"ИНН[\s:№]*?(\d{10}|\d{12})\b")
OGRN_RE = re.compile(r"ОГРН(?:ИП)?[\s:№]*?(\d{13}|\d{15})\b")
URL_RE = re.compile(r"\b(?:https?://)?(?:www\.)?([a-z0-9\-]+(?:\.[a-z0-9\-]+)*\.(?:ru|com|su|рф|net|org|pro|shop|online))\b", re.I)

MOQ_PATTERNS = [
    re.compile(r"мин(?:\.|имальн\w*)\s*(?:партия|заказ|объ[её]м\w*)\s*[:\-–]?\s*([^\n.;]{1,60})", re.I),
    re.compile(r"(?:оптом|заказ|партия|отгрузка)\s+от\s+(\d[\d\s.,]*\s*(?:кг|т(?:онн\w*)?|шт|руб\w*|₽|р\.?|мешк\w*|короб\w*))", re.I),
]
PRICE_PATTERNS = [
    re.compile(r"[Цц]ена\s+от\s+(\d[\d\s]*(?:[.,]\d+)?)\s*(₽|руб\w*|р\.)?(?:\s*/\s*(кг|л|шт|т))?"),
    re.compile(r"от\s+(\d[\d\s]*(?:[.,]\d+)?)\s*(?:₽|руб\w*|р\.)\s*/\s*(кг|л|шт|т)", re.I),
]
CERT_KEYWORDS = [
    "сертификат", "декларац", "гост", "ту ", "халяль", "haccp", "хассп", "iso 22000",
    "еас", "eac", "меркурий", "ветеринарн", "fssc", "органик",
]
DELIVERY_KEYWORDS = ["доставк", "отгрузк", "самовывоз", "транспортн", "логистик", "экспорт"]
LIQUIDATION_PATTERNS = [
    re.compile(r"деятельность\s+прекращена\s+(\d{2}\.\d{2}\.\d{4})", re.I),
    re.compile(r"(ликвидирован\w*|в\s+стадии\s+ликвидации|банкрот\w*)", re.I),
]


def clean_space(text: str) -> str:
    return re.sub(r"[ \t ]+", " ", text).strip()


def normalize_phone(raw: str) -> Optional[str]:
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits[0] in "78":
        digits = "7" + digits[1:]
    else:
        return None
    return f"+7 ({digits[1:4]}) {digits[4:7]}-{digits[7:9]}-{digits[9:11]}"


def find_phones(text: str, limit: int = 4) -> list[str]:
    out: list[str] = []
    for m in PHONE_RE.finditer(text):
        p = normalize_phone(m.group(0))
        if p and p not in out:
            out.append(p)
        if len(out) >= limit:
            break
    return out


def find_emails(text: str, limit: int = 3) -> list[str]:
    out: list[str] = []
    for m in EMAIL_RE.finditer(text):
        e = m.group(0).strip(".").lower()
        if e.endswith((".png", ".jpg", ".svg", ".webp")) or "example" in e:
            continue
        if e not in out:
            out.append(e)
        if len(out) >= limit:
            break
    return out


def find_inn(text: str) -> Optional[str]:
    m = INN_RE.search(text)
    return m.group(1) if m else None


def find_moq(text: str) -> Optional[str]:
    for pat in MOQ_PATTERNS:
        m = pat.search(text)
        if m:
            val = clean_space(m.group(1)).rstrip(",")
            if val and val.lower() not in {"оптом"}:
                return val
    return None


def moq_to_kg(moq: Optional[str]) -> Optional[float]:
    """Переводит «от 500 кг» / «20 тонн» в килограммы; иначе None."""
    if not moq:
        return None
    m = re.search(r"(\d[\d\s]*(?:[.,]\d+)?)\s*(кг|т\b|тонн\w*)", moq, re.I)
    if not m:
        return None
    num = float(m.group(1).replace(" ", "").replace(",", "."))
    return num * 1000 if m.group(2).lower().startswith("т") else num


def find_price(text: str) -> tuple[Optional[float], str]:
    """Возвращает (минимальная цена, единица) — первую найденную «цену от»."""
    for pat in PRICE_PATTERNS:
        m = pat.search(text)
        if m:
            value = float(m.group(1).replace(" ", "").replace(",", "."))
            unit = ""
            groups = [g for g in m.groups()[1:] if g]
            per = next((g for g in groups if g in {"кг", "л", "шт", "т"}), None)
            unit = f"₽/{per}" if per else "₽"
            return value, unit
    return None, ""


def sentences_with(text: str, keywords: list[str], limit: int = 3, max_len: int = 220) -> list[str]:
    """Короткие фрагменты текста, где встречаются ключевые слова."""
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    out: list[str] = []
    for part in parts:
        low = part.lower()
        if any(k in low for k in keywords):
            frag = clean_space(part)[:max_len]
            if len(frag) > 15 and frag not in out:
                out.append(frag)
        if len(out) >= limit:
            break
    return out


def find_certificates(text: str) -> list[str]:
    return sentences_with(text, CERT_KEYWORDS, limit=3)


def find_delivery(text: str) -> list[str]:
    return sentences_with(text, DELIVERY_KEYWORDS, limit=3)


def find_liquidation(text: str) -> Optional[str]:
    for pat in LIQUIDATION_PATTERNS:
        m = pat.search(text)
        if m:
            return clean_space(m.group(0))
    return None


def find_websites(text: str, exclude: tuple[str, ...] = ()) -> list[str]:
    out = []
    for m in URL_RE.finditer(text):
        dom = m.group(1).lower()
        if any(dom.endswith(x) for x in exclude) or "@" in text[max(0, m.start() - 1):m.start()]:
            continue
        if dom not in out:
            out.append(dom)
    return out
