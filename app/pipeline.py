"""Конвейер сбора: поиск → загрузка страниц → разбор → обогащение с сайта → дедупликация → оценка."""
from __future__ import annotations

import asyncio
import logging
from typing import Callable, Optional
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx

import re
from datetime import date

from . import categories, regions, scoring
from .parsers import productcenter, search, website

log = logging.getLogger("pipeline")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; FoodSupplierFinder/1.0; +supplier-search prototype)",
    "Accept-Language": "ru-RU,ru;q=0.9",
}
REQUEST_DELAY = 0.7  # вежливая пауза между запросами к одному сайту, сек
RETRIES = 1          # повтор при таймауте, 429 и 5xx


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
            for attempt in range(RETRIES + 1):
                try:
                    r = await self.client.get(url)
                    await asyncio.sleep(REQUEST_DELAY)
                    if r.status_code == 200 and "text/html" in r.headers.get("content-type", "text/html"):
                        return r.text
                    if r.status_code not in (429, 500, 502, 503, 504):
                        log.info("skip %s: HTTP %s", url, r.status_code)
                        return None
                    log.info("retry %s: HTTP %s", url, r.status_code)
                except httpx.HTTPError as e:
                    log.info("fail %s (попытка %d): %s", url, attempt + 1, e)
                await asyncio.sleep(REQUEST_DELAY * (attempt + 2))  # пауза растёт с каждой попыткой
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

    cat_url = productcenter.catalog_url(category, city)
    if cat_url and city:
        html = await fetcher.get(cat_url)
        found = productcenter.parse_catalog(html or "")
        progress(f"Рубрика каталога по региону «{city}»: {plural(len(found), 'карточка', 'карточки', 'карточек')}")
        cards += found

    queries = [f"{category} {city}".strip(), category] if city else [category]
    for q in queries:
        html = await fetcher.get(productcenter.search_url(q))
        if html is None:
            progress(f"Каталог ProductCenter недоступен (поиск «{q}») — нет ответа или запрет robots.txt")
            continue
        found = productcenter.parse_catalog(html)
        progress(f"Каталог ProductCenter, поиск «{q}»: {plural(len(found), 'карточка', 'карточки', 'карточек')}")
        cards += found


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
    # запас карточек: часть отсеется как нерелевантная или окажется повтором той же компании
    return cards[: max_links * 3], list(dict.fromkeys(sites))[: max(3, max_links // 2)]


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


def plural(n: int, one: str, few: str, many: str) -> str:
    k = n % 100
    word = many if 11 <= k <= 14 else one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many
    return f"{n} {word}"


def query_stems(query: str) -> list[str]:
    words = [w for w in re.findall(r"[а-яёa-z0-9\-]+", query.lower().replace("ё", "е")) if len(w) > 2]
    return [w[: max(4, len(w) - 2)] if len(w) > 5 else w for w in words]


def is_relevant(s: dict, query: str) -> bool:
    """Поиск каталога нечёткий: «замороженные овощи» может вернуть «инвертный сироп».
    Оставляем карточку, если в товаре, названии или описании есть хотя бы половина слов запроса."""
    stems = query_stems(query)
    if not stems:
        return True
    hay = " ".join([s.get("name", ""), " ".join(s.get("products", [])), s.get("description", "")]).lower().replace("ё", "е")
    hits = sum(1 for st in stems if st in hay)
    if hits < (len(stems) + 1) // 2:
        return False
    # по категории проверяем название товара (а если его нет — название компании и описание),
    # а не всё описание целиком: там бывает «для молочной промышленности»
    products = s.get("products") or []
    if products:
        return any(categories.fits_query(p, query) for p in products)
    return categories.fits_query(" ".join([s.get("name", ""), s.get("description", "")]), query)


def company_key(s: dict) -> str:
    """ИНН, иначе домен сайта, иначе название+телефон (у карточек без ИНН и сайта)."""
    if s.get("inn"):
        return "inn:" + s["inn"]
    host = urlparse(s.get("website") or "").netloc.replace("www.", "")
    if host:
        return "web:" + host
    name = re.sub(r"[^а-яёa-z0-9]", "", (s.get("name") or "").lower())
    return "name:" + name + ":" + "".join((s.get("phones") or [""])[:1])


def dedupe(suppliers: list[dict]) -> list[dict]:
    """Склеиваем дубли по ИНН, затем по домену сайта."""
    seen: dict[str, dict] = {}
    for s in suppliers:
        key = company_key(s)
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
        if city and not regions.from_city(city) and city.lower() not in productcenter.REGION_SLUGS:
            progress(f"Город «{city}» не найден в справочнике: ищу по всей России, город учитывается только в тексте запроса")
        cards, sites = await discover(fetcher, category, city, max_links, progress)
        progress(f"Кандидатов: карточек каталога {len(cards)}, сайтов {len(sites)}")
        if not cards and not sites:
            progress("Источники не ответили или ничего не нашли: проверьте доступ сервера в интернет "
                     "и попробуйте более общий запрос (например, «мука» вместо «мука в/с 50 кг»)")

        results: list[dict] = []
        seen: set[str] = set()
        fetched = skipped_irrelevant = 0
        # Каталог часто выдаёт несколько товаров одной компании подряд: считаем лимит по компаниям,
        # а не по карточкам, и не тратим запросы на повторы (но не больше 3×лимита загрузок)
        for url in cards:
            if len(seen) >= max_links or fetched >= max_links * 3:
                break
            html = await fetcher.get(url)
            fetched += 1
            if not html:
                continue
            s = productcenter.parse_card(html, url)
            if not is_relevant(s, category):
                skipped_irrelevant += 1
                continue
            key = company_key(s)
            if key in seen:
                results.append(s)  # дубль склеится в dedupe: соберём товары компании в одну карточку
                continue
            seen.add(key)
            s = await enrich_from_site(fetcher, s)
            results.append(s)
            progress(f"[{len(seen)}/{max_links}] {s.get('name') or url}")
        if skipped_irrelevant:
            progress(f"Отброшено нерелевантных карточек (нет слов из запроса в товаре и описании): {skipped_irrelevant}")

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
            if not is_relevant({"name": d["name"], "products": [d["title"]] if d["title"] else [],
                                "description": d["description"]}, category):
                progress(f"Пропущен (не по запросу): {url}")
                continue
            s = website.merge({"id": f"web-{urlparse(url).netloc}", "found_via": "web", "source_url": url, "status": "unknown",
                               "categories": [], "products": [d["title"]] if d["title"] else [],
                               "warnings": ["Найден через поисковик: данные только с сайта, без реквизитов каталога"],
                               "city": "", "price_text": "", "has_documents": False}, d)
            s = await enrich_from_site(fetcher, s)
            if s.get("phones") or s.get("emails"):
                results.append(s)
                progress(f"Сайт: {s.get('name') or url}")

        for s in results:
            s.update(categories.normalize(s, query=category))
            # Город и регион — только из источника. Город из запроса не приписываем:
            # иначе сайт без адреса «оказался бы» в Москве.
            if not s.get("region"):
                s["region"] = regions.from_city(s.get("city", "")) or ""
            s["collected_at"] = date.today().isoformat()
            s.pop("description", None)
            if s.get("inn") and s.get("status") == "unknown":
                s["status"] = "active"
            s["warnings"] = list(dict.fromkeys(s.get("warnings", [])))
        out = [scoring.apply(s) for s in dedupe(results)]
        progress(f"Готово: {plural(len(out), 'поставщик', 'поставщика', 'поставщиков')}"
                 + ("" if out else ". По этому запросу в открытых источниках ничего не нашлось — попробуйте "
                    "более общую формулировку или другой регион"))
        return out
    finally:
        if own:
            await fetcher.close()
