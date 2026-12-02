"""Конвейер сбора: поиск → загрузка страниц → разбор → обогащение с сайта → дедупликация → оценка."""
from __future__ import annotations

import asyncio
import logging
from typing import Callable, Optional
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx

from . import categories, scoring
from .parsers import productcenter, search, website

log = logging.getLogger("pipeline")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; FoodSupplierFinder/1.0; +supplier-search prototype)",
    "Accept-Language": "ru-RU,ru;q=0.9",
}
REQUEST_DELAY = 0.7  # вежливая пауза между запросами к одному сайту, сек


class Fetcher:
    """HTTP-клиент с вежливостью: честный User-Agent, robots.txt, пауза, ≤4 параллельных запроса."""

    def __init__(self, client: Optional[httpx.AsyncClient] = None, respect_robots: bool = True):
        self.client = client or httpx.AsyncClient(headers=HEADERS, timeout=15, follow_redirects=True)
        self._lock: Optional[asyncio.Semaphore] = None  # создаётся внутри цикла событий (важно для Python 3.8)
        self.respect_robots = respect_robots
        self._robots: dict[str, Optional[RobotFileParser]] = {}

    async def allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        host = urlparse(url)
        key = f"{host.scheme}://{host.netloc}"
        if key not in self._robots:
            rp = None
            try:
                r = await self.client.get(key + "/robots.txt")
                if r.status_code == 200:
                    rp = RobotFileParser()
                    rp.parse(r.text.splitlines())
            except httpx.HTTPError:
                pass
            self._robots[key] = rp  # нет robots.txt — ограничений нет
        rp = self._robots[key]
        return rp is None or rp.can_fetch(HEADERS["User-Agent"], url)

    async def get(self, url: str) -> Optional[str]:
        if not await self.allowed(url):
            log.info("robots.txt запрещает %s", url)
            return None
        if self._lock is None:
            self._lock = asyncio.Semaphore(4)
        async with self._lock:
            try:
                r = await self.client.get(url)
                await asyncio.sleep(REQUEST_DELAY)
                if r.status_code == 200 and "text/html" in r.headers.get("content-type", "text/html"):
                    return r.text
                log.info("skip %s: HTTP %s", url, r.status_code)
            except httpx.HTTPError as e:
                log.info("fail %s: %s", url, e)
        return None

    async def close(self):
        await self.client.aclose()


async def discover(fetcher: Fetcher, category: str, city: str, max_links: int,
                   progress: Callable[[str], None] = lambda m: None) -> tuple[list[str], list[str]]:
    """Возвращает (карточки каталога, прочие сайты-кандидаты).

    Порядок источников: 1) поиск по каталогу ProductCenter (сначала с городом, потом без),
    2) рубрика каталога, если категория известна, 3) поисковик DuckDuckGo — сайты оптовиков."""
    cards: list[str] = []
    sites: list[str] = []

    queries = [f"{category} {city}".strip(), category] if city else [category]
    for q in queries:
        html = await fetcher.get(productcenter.search_url(q))
        if html is None:
            progress(f"Каталог ProductCenter недоступен (поиск «{q}») — нет ответа или запрет robots.txt")
            continue
        found = productcenter.parse_catalog(html)
        progress(f"Каталог ProductCenter, поиск «{q}»: {len(found)} карточек")
        cards += found

    cat_url = productcenter.catalog_url(category, city)
    if cat_url:
        html = await fetcher.get(cat_url)
        cards += productcenter.parse_catalog(html or "")

    for q in search.build_queries(category, city):
        html = await fetcher.get(search.ddg_url(q))
        if html is None or search.ddg_blocked(html):
            progress("Поисковик DuckDuckGo не ответил или ограничил запросы — продолжаю с каталогом")
            break
        for res in search.parse_ddg(html):
            url = res["url"]
            if productcenter.is_card_url(url):
                cards.append(url)
            elif "productcenter.ru" not in url and search.is_supplier_candidate(url):
                sites.append(f"{urlparse(url).scheme}://{urlparse(url).netloc}")

    cards = productcenter.prefer_products(list(dict.fromkeys(cards)))
    return cards[:max_links], list(dict.fromkeys(sites))[: max(3, max_links // 2)]


async def enrich_from_site(fetcher: Fetcher, supplier: dict) -> dict:
    url = supplier.get("website")
    if not url:
        return supplier
    html = await fetcher.get(url)
    if not html:
        return supplier
    data = website.parse_site(html, url)
    for extra in website.extra_pages(html, url):
        extra_html = await fetcher.get(extra)
        if extra_html:
            more = website.parse_site(extra_html, extra)
            for k in ("phones", "emails", "certificates", "delivery"):
                data[k] = list(dict.fromkeys(data[k] + more[k]))
            for k in ("inn", "moq_text", "liquidation"):
                data[k] = data[k] or more[k]
            for k, unit in (("moq_kg", None), ("price_from", "price_unit")):
                if data[k] is None and more[k] is not None:
                    data[k] = more[k]
                    if unit:
                        data[unit] = more[unit]
    return website.merge(supplier, data)


def dedupe(suppliers: list[dict]) -> list[dict]:
    """Склеиваем дубли по ИНН, затем по домену сайта."""
    seen: dict[str, dict] = {}
    for s in suppliers:
        key = s.get("inn") or urlparse(s.get("website") or "").netloc.replace("www.", "") or s["id"]
        if key in seen:
            base = seen[key]
            base["products"] = list(dict.fromkeys(base.get("products", []) + s.get("products", [])))[:8]
            base = website.merge(base, {**s, "certificates": [], "delivery": [], "liquidation": None})
            seen[key] = base
        else:
            seen[key] = s
    return list(seen.values())


async def run(category: str, city: str = "", max_links: int = 12,
              progress: Callable[[str], None] = lambda m: None,
              fetcher: Optional[Fetcher] = None) -> list[dict]:
    own = fetcher is None
    fetcher = fetcher or Fetcher()
    try:
        progress(f"Ищу источники: «{category}» {city}".strip())
        cards, sites = await discover(fetcher, category, city, max_links, progress)
        progress(f"Найдено карточек каталога: {len(cards)}, сайтов: {len(sites)}")
        if not cards and not sites:
            progress("Источники не ответили или ничего не нашли: проверьте доступ сервера в интернет "
                     "и попробуйте более общий запрос (например, «мука» вместо «мука в/с 50 кг»)")

        results: list[dict] = []
        for i, url in enumerate(cards, 1):
            html = await fetcher.get(url)
            if not html:
                continue
            s = productcenter.parse_card(html, url)
            s = await enrich_from_site(fetcher, s)
            results.append(s)
            progress(f"[{i}/{len(cards)}] {s.get('name') or url}")

        for url in sites:
            if any(urlparse(r.get("website") or "").netloc == urlparse(url).netloc for r in results):
                continue
            html = await fetcher.get(url)
            if not html:
                continue
            d = website.parse_site(html, url)
            if d["is_media"]:
                progress(f"Пропущен (СМИ / портал, не поставщик): {url}")
                continue
            s = website.merge({"id": f"web-{urlparse(url).netloc}", "source_url": url, "status": "unknown",
                               "categories": [], "products": [d["title"]] if d["title"] else [],
                               "warnings": ["Найден через поисковик: данные только с сайта, без реквизитов каталога"],
                               "city": "", "price_text": "", "has_documents": False}, d)
            s = await enrich_from_site(fetcher, s)
            if s.get("phones") or s.get("emails"):
                results.append(s)
                progress(f"Сайт: {s.get('name') or url}")

        for s in results:
            s.update(categories.normalize(s, query=category))
            if city and not s.get("city"):
                s["city"] = city
            if s.get("inn") and s.get("status") == "unknown":
                s["status"] = "active"
            s["warnings"] = list(dict.fromkeys(s.get("warnings", [])))
        out = [scoring.apply(s) for s in dedupe(results)]
        progress(f"Готово: {len(out)} поставщиков")
        return out
    finally:
        if own:
            await fetcher.close()
