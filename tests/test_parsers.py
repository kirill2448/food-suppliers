import asyncio
from datetime import date
from pathlib import Path

import httpx

from app import pipeline, scoring
from app.parsers import extract, productcenter, search, website

FX = Path(__file__).parent / "fixtures"
read = lambda name: (FX / name).read_text("utf-8")


def test_extract_basics():
    assert extract.normalize_phone("8 (495) 178-0558") == "+7 (495) 178-05-58"
    assert extract.find_inn("ИНН: 7701234567, КПП") == "7701234567"
    assert extract.moq_to_kg("от 20 тонн") == 20000
    assert extract.moq_to_kg("500 кг") == 500
    assert extract.find_price("Цена от 1 250 руб/кг") == (1250.0, "₽/кг")
    assert extract.find_liquidation("По данным ФНС, деятельность прекращена 19.11.2021.")


def test_productcenter_card():
    s = productcenter.parse_card(read("pc_card.html"), "https://productcenter.ru/products/110567/muka")
    assert s["id"] == "pc-110567"
    assert s["city"] == "Москва"
    assert s["inn"] == "501209247365"
    assert s["registered"] == "2017-11-02"
    assert s["phones"][0] == "+7 (495) 178-05-58"
    assert s["emails"] == ["mukomoloff@bk.ru"]
    assert s["website"] == "https://mukomoloff.ru"
    assert s["price_from"] == 19
    assert s["moq_kg"] == 500
    assert s["has_documents"] and "ГОСТ" in s["certificates_text"]
    assert s["delivery_scope"] == "Россия"
    assert s["status"] == "active"


def test_productcenter_liquidated():
    s = productcenter.parse_card(read("pc_card_liquidated.html"), "https://productcenter.ru/products/95388/x")
    assert s["status"] == "liquidated"
    assert s["moq_kg"] == 20000
    assert scoring.score(s)[0] == 0


def test_catalog_and_urls():
    links = productcenter.parse_catalog(read("pc_catalog.html"))
    assert len(links) == 3 and all(productcenter.is_card_url(l) for l in links)
    assert productcenter.catalog_url("Мука", "Москва").endswith("r-moskovskaia-obl-191/c-moskva-3109/catalog-muka-591")
    assert productcenter.catalog_url("неизвестно") is None


def test_ddg_results():
    res = search.parse_ddg(read("ddg.html"))
    assert res[0]["url"] == "https://productcenter.ru/producers/28026/mukomoloff"
    assert [search.is_supplier_candidate(r["url"]) for r in res] == [True, True, False]


def test_website_parse_and_merge():
    d = website.parse_site(read("site.html"), "https://example-mill.ru/")
    assert d["phones"] == ["+7 (495) 123-45-67"] and d["emails"] == ["sales@example-mill.ru"]
    assert d["moq_kg"] == 1000 and d["price_from"] == 21
    assert len(website.extra_pages(read("site.html"), "https://example-mill.ru/")) == 2
    merged = website.merge({"id": "x", "phones": [], "emails": [], "price_from": None}, d)
    assert merged["price_text"].startswith("от 21")


def test_scoring_breakdown():
    s = {"phones": ["1"], "emails": ["a@b.ru"], "website": "x", "price_from": 10, "moq_text": "от 25 кг",
         "delivery_text": "по РФ", "has_documents": True, "inn": "123", "registered": "2010-01-01"}
    total, items = scoring.score(s, today=date(2026, 12, 2))
    assert total == 100 and len(items) == 9


def test_pipeline_end_to_end_offline():
    """Весь конвейер на подменённой сети: каталог + поисковик + сайт поставщика."""
    routes = {
        "https://productcenter.ru/products/r-moskovskaia-obl-191/c-moskva-3109/catalog-muka-591": read("pc_catalog.html"),
        "https://productcenter.ru/products/110567/muka-pshienichnaia-vysshiego-sorta-v-mieshkakh-50-kg": read("pc_card.html"),
        "https://productcenter.ru/products/95388/muka-vitannur-vitannur": read("pc_card_liquidated.html"),
        "https://productcenter.ru/producers/28026/mukomoloff": read("pc_card.html"),
        "https://html.duckduckgo.com/html/": read("ddg.html"),
        "https://flour-opt.example-mill.ru": read("site.html"),
        "https://flour-opt.example-mill.ru/contacts": read("site_contacts.html"),
        "https://flour-opt.example-mill.ru/dostavka": read("site_contacts.html"),
    }

    def handler(request: httpx.Request):
        url = str(request.url).rstrip("/")
        body = {k.rstrip("/"): v for k, v in routes.items()}.get(url)
        return httpx.Response(200, text=body, headers={"content-type": "text/html"}) if body else httpx.Response(404)

    pipeline.REQUEST_DELAY = 0
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    out = asyncio.run(pipeline.run("Мука", "Москва", fetcher=pipeline.Fetcher(client)))
    by_inn = {s.get("inn"): s for s in out}
    assert "501209247365" in by_inn          # карточки-дубли одного ИП склеены
    assert by_inn["5410067456"]["status"] == "liquidated"
    web = by_inn["7701234567"]                # найден через поисковик, ИНН — со страницы контактов
    assert web["has_documents"] and web["moq_kg"] == 1000
    assert all("Мука" in s["categories"] for s in out)
    assert len(out) == 3
