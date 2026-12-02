"""Обогащение карточки данными с собственного сайта поставщика.

Берём главную и, если найдена, страницу «Контакты»/«Доставка»: достаём телефоны,
email, ИНН, минимальный заказ, цены, упоминания сертификатов и доставки.
"""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from . import extract, productcenter
from .. import regions

# Новостные и справочные порталы — не поставщики
MEDIA_RE = re.compile(r"новост|журнал|статьи|все о рынке|аналитик|рейтинг|топ-\d|обзор|форум|википед|[сc]правочник|агрегатор|портал|^поставщики\s*\||маркетплейс|каталог поставщиков|доска объявлений|система выбора поставщиков|news|blog", re.I)

EXTRA_PAGE_HINTS = ("контакт", "contact", "доставк", "delivery", "оплат", "сертификат", "о компании", "about")


def parse_site(html: str, url: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    title = soup.title.get_text(" ").strip() if soup.title else ""
    og = soup.find("meta", attrs={"property": "og:site_name"})
    # Заголовок страницы — это реклама («Купить гречку оптом…»), а не название компании:
    # берём og:site_name, иначе домен; заголовок идёт в описание товаров
    host = re.sub(r"^www\.", "", urlparse(url).netloc)  # не removeprefix: поддерживаем Python 3.8
    name = (og.get("content", "").strip() if og else "") or host
    text = "\n".join(l.strip() for l in soup.get_text("\n").splitlines() if l.strip())

    # tel:/mailto: ссылки надёжнее текста
    phones = [extract.normalize_phone(a["href"][4:]) for a in soup.select('a[href^="tel:"]')]
    emails = [a["href"][7:].split("?")[0].lower() for a in soup.select('a[href^="mailto:"]')]
    phones = [p for p in dict.fromkeys(phones) if p] or extract.find_phones(text)
    emails = list(dict.fromkeys(e for e in emails if "@" in e)) or extract.find_emails(text)

    price, unit = extract.find_price(text)
    moq = extract.find_moq(text)
    # Город — только если сайт сам его называет (в заголовке или первых абзацах)
    head = (title + " " + text[:1500]).lower().replace("ё", "е")
    city = next((c.title() for c in regions.CITY_TO_REGION
                 if re.search(r"(?<![а-я])" + regions.city_stem(c), head)), "")
    return {
        "city": city,
        "delivery_scope": productcenter.delivery_scope(text),
        "region": regions.from_city(city) or "",
        "name": extract.clean_space(name)[:120],
        "website": f"{urlparse(url).scheme}://{urlparse(url).netloc}",
        "phones": phones[:4],
        "emails": emails[:3],
        "inn": extract.find_inn(text) or "",
        "price_from": price,
        "price_unit": unit,
        "moq_text": moq or "",
        "moq_kg": extract.moq_to_kg(moq),
        "certificates": extract.find_certificates(text),
        "delivery": extract.find_delivery(text),
        "liquidation": extract.find_liquidation(text),
        "description": extract.clean_space(text[:400]),
        "title": extract.clean_space(title)[:140],
        "is_media": bool(MEDIA_RE.search(title + " " + host)),
    }


def extra_pages(html: str, url: str, limit: int = 2) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    host = urlparse(url).netloc
    out: list[str] = []
    for a in soup.find_all("a", href=True):
        label = (a.get_text(" ") + " " + a["href"]).lower()
        if any(h in label for h in EXTRA_PAGE_HINTS):
            full = urljoin(url, a["href"])
            if urlparse(full).netloc == host and full not in out and full.rstrip("/") != url.rstrip("/"):
                out.append(full)
        if len(out) >= limit:
            break
    return out


def merge(base: dict, site: dict) -> dict:
    """Дополняет пустые поля карточки данными сайта, ничего не затирая."""
    merged = dict(base)
    if not merged.get("name") and site.get("name"):
        merged["name"] = site["name"]
    for key in ("phones", "emails"):
        merged[key] = list(dict.fromkeys((merged.get(key) or []) + (site.get(key) or [])))[:4]
    for key in ("inn", "moq_text", "website", "city", "region", "delivery_scope"):
        if not merged.get(key) and site.get(key):
            merged[key] = site[key]
    if merged.get("moq_kg") is None and site.get("moq_kg") is not None:
        merged["moq_kg"] = site["moq_kg"]
    if merged.get("price_from") is None and site.get("price_from") is not None:
        merged["price_from"], merged["price_unit"] = site["price_from"], site["price_unit"]
        merged["price_text"] = f"от {site['price_from']:g} {site['price_unit']} (сайт)"
    if site.get("certificates") and not merged.get("certificates_text"):
        merged["certificates_text"] = "; ".join(site["certificates"])
        merged["has_documents"] = True
    if site.get("delivery") and not merged.get("delivery_text"):
        merged["delivery_text"] = "; ".join(site["delivery"])
    if site.get("liquidation"):
        merged.setdefault("warnings", []).append(f"На сайте: {site['liquidation']}")
    return merged
