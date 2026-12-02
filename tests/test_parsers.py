import asyncio
import json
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
    assert s["id"] == "pc-prod-110567"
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


def test_productcenter_real_page_structure():
    """Структура настоящей карточки: метка и значение — в разных строках, внизу «Похожие товары»
    с ценами других компаний, в шапке — чужой город."""
    s = productcenter.parse_card(read("pc_card_real.html"), "https://productcenter.ru/products/97036/muka-pshienichnaia")
    assert s["name"] == "Производитель растительного масла «Бунге СНГ»"
    assert s["products"] == ["Мука пшеничная"]
    assert s["price_from"] is None and s["price_text"] == "Договорная"   # не 36,50 из «Похожих товаров»
    assert s["moq_kg"] == 20000
    assert s["city"] == "Москва"
    assert s["inn"] == "7743084941" and s["registered"] == "2004-03-01"
    assert s["phones"] == ["+7 (495) 721-18-18"] and s["emails"] == ["bungepro@bunge.com"]
    assert s["website"] == "https://bungepro.ru"
    assert s["has_documents"] and "ГОСТ" in s["certificates_text"]
    assert "ВЕЛИКИЙ" not in s["certificates_text"].upper()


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


def test_prefer_products_and_search_url():
    links = ["https://productcenter.ru/products/1/a", "https://productcenter.ru/producers/1/b",
             "https://productcenter.ru/producers/2/c"]
    assert productcenter.prefer_products(links) == [links[0], links[2]]
    assert productcenter.search_url("дой-пак").startswith("https://productcenter.ru/search/?q=")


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
        "https://productcenter.ru/search/": read("pc_catalog.html"),
        "https://productcenter.ru/robots.txt": "User-agent: *\nDisallow: /cp/\nDisallow: /products/95388/\n",
        "https://flour-opt.example-mill.ru": read("site.html"),
        "https://flour-opt.example-mill.ru/contacts": read("site_contacts.html"),
        "https://flour-opt.example-mill.ru/dostavka": read("site_contacts.html"),
    }

    def handler(request: httpx.Request):
        url = str(request.url)
        if "duckduckgo" in url or "/search/" in url:   # поисковые запросы: ответ не зависит от q
            url = url.split("?")[0]
        url = url.rstrip("/")
        body = {k.rstrip("/"): v for k, v in routes.items()}.get(url)
        ctype = "text/plain" if url.endswith("robots.txt") else "text/html"
        return httpx.Response(200, text=body, headers={"content-type": ctype}) if body else httpx.Response(404)

    pipeline.REQUEST_DELAY = 0
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    out = asyncio.run(pipeline.run("Мука", "Москва", fetcher=pipeline.Fetcher(client)))
    by_inn = {s.get("inn"): s for s in out}
    assert "501209247365" in by_inn          # карточки-дубли одного ИП склеены
    assert "5410067456" not in by_inn         # карточка закрыта в robots.txt — не скачиваем
    web = by_inn["7701234567"]                # найден через поисковик, ИНН — со страницы контактов
    assert web["has_documents"] and web["moq_kg"] == 1000
    assert all(s["categories"] == ["Мука и крупы"] and s["found_by"] == ["Мука"] for s in out)
    assert len(out) == 2


def test_db_merges_same_inn(tmp_path, monkeypatch):
    from app import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.sqlite3")
    db.init(seed=True)
    n = len(db.list_suppliers())
    db.save_note("pc-28026", "contacted", "звонили")
    db.upsert_many([{"id": "pc-prod-110567", "name": "Мукомолофф (новый сбор)", "inn": "501209247365",
                     "phones": ["+7 (495) 178-05-58"], "status": "active"}])
    rows = {s["id"]: s for s in db.list_suppliers()}
    assert len(rows) == n and rows["pc-28026"]["note"] == "звонили"


def test_real_client_headers_are_valid():
    """Заголовки HTTP — только ASCII: кириллица в User-Agent роняла сбор на реальном клиенте."""
    for k, v in pipeline.HEADERS.items():
        v.encode("ascii")
    f = pipeline.Fetcher()  # настоящий клиент с заголовками по умолчанию
    req = f.client.build_request("GET", "https://productcenter.ru/search/?q=паприка")
    assert req.headers["user-agent"].startswith("Mozilla/5.0")
    asyncio.run(f.close())


def test_query_never_becomes_category():
    from app import categories
    s = categories.normalize({"categories": ["гречка"], "products": ["Гречиха, мешки 20 кг"], "name": "X"})
    assert s["categories"] == ["Мука и крупы"] and s["found_by"] == ["гречка"]
    assert categories.classify(["Сладкий чили для курицы"]) == ["Специи и приправы"]
    assert categories.classify(["Упаковка для муки"]) == ["Упаковка и одноразовая посуда"]
    assert categories.classify(["Пищевое сырьё"], query="крупа") == ["Мука и крупы"]


def test_seed_categories_are_from_taxonomy():
    import json
    from app import categories
    data = json.loads((FX.parent.parent / "static" / "data" / "suppliers.json").read_text("utf-8"))
    assert all(c in categories.ALL for s in data["suppliers"] for c in s["categories"])


def test_db_migrates_old_query_categories(tmp_path, monkeypatch):
    from app import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.sqlite3")
    db.init(seed=False)
    with db.conn() as c:  # запись в старом формате, как её сохраняла прошлая версия
        c.execute("INSERT INTO suppliers(id, data) VALUES(?, ?)", ("old", json.dumps(
            {"id": "old", "name": "Сибирское поле", "categories": ["гречка"], "products": ["Гречиха"]})))
    db.init(seed=False)
    s = db.list_suppliers()[0]
    assert s["categories"] == ["Мука и крупы"] and s["found_by"] == ["гречка"]


def test_classifier_edge_cases_from_real_data():
    from app import categories
    assert categories.classify(["Гречка зеленая непропаренная"]) == ["Мука и крупы"]
    assert categories.classify(["Гречка с говядиной"], name="Лавка Соколова") == ["Мука и крупы", "Мясо и птица"]
    assert categories.classify(["Рисовая мука"]) == ["Мука и крупы"]
    assert categories.classify(["Сок яблочный, 1 л"]) == ["Напитки"]
    assert categories.classify(["Укроп, петрушка — зелень свежая"]) == ["Овощи, фрукты, сухофрукты"]


def test_city_with_hyphen_and_two_words():
    for city in ["Санкт-Петербург", "Ростов-на-Дону", "Нижний Новгород", "Москва"]:
        html = f"<html><body><h1>Товар</h1><div>от производителя, г.{city}</div></body></html>"
        assert productcenter.parse_card(html, "https://productcenter.ru/products/1/x")["city"] == city


def test_site_name_and_media_filter():
    shop = website.parse_site("<html><head><title>Купить гречку оптом от производителя</title></head></html>",
                              "https://www.grechka-opt.ru/")
    assert shop["name"] == "grechka-opt.ru" and shop["title"].startswith("Купить гречку") and not shop["is_media"]
    media = website.parse_site("<html><head><title>Все о рынке зерна, муки, крупы в России</title></head></html>",
                               "https://zerno-news.ru/")
    assert media["is_media"]


def test_bugs_found_on_live_scenarios():
    from app import categories, regions
    from app.parsers.extract import find_moq, valid_inn
    # «Аривера»: «заказ от 20 000 рублей» не должно стать «20 000 т»
    assert find_moq("мин. партия:\nоптом\nМинимальный заказ от 20 000 рублей.") == "20 000 рублей"
    assert find_moq("Минимальный заказ небольшой, можно брать под конкретный заказ") is None
    assert not valid_inn("1111") and not valid_inn("4564566565") and valid_inn("7743084941")
    assert regions.from_address("Краснодарский край, Краснодар, ул. Онежская, 64") == "Краснодарский край"
    assert regions.from_address("Московская область, Москва, ул. Кожевническая, 14") == "Москва и МО"
    assert regions.from_address("Татарстан респ., Казань,") == "Татарстан"
    q = "молочная продукция"
    assert not categories.fits_query("Танки для молочной промышленности", q)
    assert not categories.fits_query("Вишня замороженная без косточки", q)
    assert categories.fits_query("Сыр «Булка копченая»", q)
    assert not pipeline.is_relevant({"name": "ООО ЛД Сиверс", "products": ["Инвертный сироп"]}, "замороженные овощи")
    assert not categories.fits_query("Estrudo Siberia (Говядина) для собак", "мясо говядина")


def test_site_city_only_from_site_text():
    d = website.parse_site("<html><head><title>Замороженные продукты оптом в Санкт-Петербурге</title></head></html>",
                           "https://impice.ru/")
    assert d["city"] == "Санкт-Петербург" and d["region"] == "Санкт-Петербург и ЛО"
    d = website.parse_site("<html><head><title>Замороженные продукты оптом</title></head></html>", "https://x.ru/")
    assert d["city"] == "" and d["region"] == ""


def test_relevance_on_product_titles():
    assert not pipeline.is_relevant({"name": "AGRO-BOX", "products": ["Пластиковые ящики молочные"]}, "молочная продукция")
    assert pipeline.is_relevant({"name": "БИОТА", "products": [], "description": "Производитель кисломолочной продукции"}, "молочная продукция")
    assert not pipeline.is_relevant({"name": "krd.mukomoloff.ru", "products": ["Мука оптом — купить в Краснодаре"],
                                     "description": ""}, "молочная продукция")
