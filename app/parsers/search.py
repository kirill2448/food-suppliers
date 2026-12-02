"""Поиск страниц поставщиков в открытом вебе.

По умолчанию — HTML-версия DuckDuckGo (не требует ключа). Запросы строятся так,
чтобы в выдачу попадали карточки каталога производителей и сайты оптовиков.
Провайдер изолирован в одной функции — его легко заменить на Яндекс Поиск API.
"""
from __future__ import annotations

from urllib.parse import parse_qs, unquote, urlparse

from bs4 import BeautifulSoup

DDG_URL = "https://html.duckduckgo.com/html/"

# Агрегаторы и маркетплейсы, которые не являются сайтом поставщика
SKIP_DOMAINS = (
    "yandex.", "google.", "avito.ru", "hh.ru", "wikipedia.org", "youtube.com", "vk.com",
    "ozon.ru", "wildberries.ru", "market.yandex", "2gis.", "pulscen.ru", "tiu.ru", "dzen.ru",
    # справочники организаций и доски объявлений: это не поставщики
    "jsprav.ru", "yopt.org", "rusprofile.ru", "list-org.com", "zoon.ru", "yell.ru", "orgpage.ru",
    "spark-interfax.ru", "checko.ru", "flagma.", "blizko.ru", "satu.kz", "b2b-center.ru", "foodsuppliers.ru", "fis.ru",
)


def build_queries(category: str, city: str = "") -> list[str]:
    where = f" {city}" if city else ""
    return [
        f"site:productcenter.ru {category} оптом{where}",
        f"{category} оптом от производителя{where} поставщик",
    ]


def ddg_url(query: str) -> str:
    from urllib.parse import quote_plus
    return f"{DDG_URL}?q={quote_plus(query)}&kl=ru-ru"


def ddg_blocked(html: str) -> bool:
    """DuckDuckGo отвечает проверкой на бота частым запросам с серверов."""
    low = (html or "").lower()
    return "anomaly" in low or "challenge" in low


def parse_ddg(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    results = []
    for a in soup.select("a.result__a"):
        href = a.get("href", "")
        if "uddg=" in href:  # ссылка-редирект DDG
            href = unquote(parse_qs(urlparse(href).query).get("uddg", [href])[0])
        if not href.startswith("http"):
            continue
        snippet_el = a.find_parent(class_="result")
        snippet = snippet_el.select_one(".result__snippet") if snippet_el else None
        results.append({
            "url": href,
            "title": a.get_text(" ").strip(),
            "snippet": snippet.get_text(" ").strip() if snippet else "",
        })
    return results


def is_supplier_candidate(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return not any(s in host for s in SKIP_DOMAINS)
