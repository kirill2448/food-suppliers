"""Парсер карточек ProductCenter.ru — открытого каталога российских производителей.

Почему этот источник: в карточках есть структурированные поля, важные закупщику
(«мин. партия», «Цена от», реквизиты с ИНН, контакты, предупреждение ФНС
о прекращении деятельности). Разбор идёт по текстовым меткам, а не по CSS-классам.
"""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from . import extract
from .. import regions

BASE = "https://productcenter.ru"
CARD_RE = re.compile(r"^/(products|producers)/(\d+)/[\w\-]+/?$")

# Слаги каталогов, подсмотренные в URL самого сайта
CATEGORY_SLUGS = {
    "мука": "catalog-muka-591",
    "крупы": "catalog-krupy-601",
    "рис": "catalog-ris-602",
    "мясо": "catalog-miaso-203",
    "свинина": "catalog-svinina-519",
    "одноразовая посуда": "catalog-odnorazovaia-posuda-486",
    "консервы": "catalog-konsiervy-615",
    "рыбные консервы": "catalog-rybnyie-konsiervy-618",
}
REGION_SLUGS = {
    "москва": "r-moskovskaia-obl-191/c-moskva-3109",
    "московская область": "r-moskovskaia-obl-191",
    "санкт-петербург": "r-lieningradskaia-obl-186/c-sankt-pietierburg-3037",
    "новосибирск": "r-novosibirskaia-obl-195",
    "краснодар": "r-krasnodarskii-krai-182",
    "екатеринбург": "r-svierdlovskaia-obl-209/c-iekatierinburg-3746",
    "казань": "r-tatarstan-riesp-214/c-kazan-3900",
}

LABELS = {
    "address": r"Адрес",
    "phone": r"Телефон",
    "whatsapp": r"WhatsApp",
    "email": r"Электронная почта",
    "website": r"Официальный сайт",
    "legal_name": r"Наименование",
    "inn": r"ИНН",
    "legal_address": r"Юридический адрес",
    "registered": r"Дата регистрации",
}


def catalog_url(category: str, city: str = "") -> Optional[str]:
    slug = CATEGORY_SLUGS.get(category.strip().lower())
    if not slug:
        return None
    region = REGION_SLUGS.get(city.strip().lower())
    return f"{BASE}/products/{region}/{slug}" if region else f"{BASE}/products/{slug}"


def search_url(query: str) -> str:
    """Встроенный поиск каталога: работает по любому товару, а не только по рубрикам."""
    from urllib.parse import quote
    return f"{BASE}/search/?q={quote(query)}"


def prefer_products(links: list[str]) -> list[str]:
    """В выдаче рядом стоят карточка товара и карточка её производителя с тем же номером.
    Оставляем товар: там есть «мин. партия» и «цена от», а реквизиты те же."""
    product_ids = {m.group(2) for l in links if (m := CARD_RE.match(_path(l))) and m.group(1) == "products"}
    return [l for l in links if not ((m := CARD_RE.match(_path(l))) and m.group(1) == "producers" and m.group(2) in product_ids)]


def _path(url: str) -> str:
    return re.sub(r"^https?://(www\.)?productcenter\.ru", "", url).split("?")[0]


def is_card_url(url: str) -> bool:
    path = re.sub(r"^https?://(www\.)?productcenter\.ru", "", url)
    return bool(CARD_RE.match(path.split("?")[0]))


def page_text(html: str) -> tuple[BeautifulSoup, str]:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    text = soup.get_text("\n")
    text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
    return soup, text


def _field(text: str, label: str) -> Optional[str]:
    m = re.search(rf"(?:^|\n){label}\s*[:|]?\s*\n?\s*([^\n]+)", text)
    if not m:
        return None
    val = m.group(1).strip(" |:")
    return val or None


END_MARKERS = ("\nПохожие товары", "\nПродукция компании", "\nКомпания на карте", "\nДругие производители")


def main_block(text: str, title: str) -> str:
    """Часть страницы о самой компании: от заголовка до блоков с чужими товарами.

    Ниже карточки сайт показывает «Похожие товары» других производителей с их ценами —
    без обрезки парсер приписал бы поставщику чужую цену."""
    start = text.find("\n" + title + "\n") if title else -1
    start = start if start >= 0 else 0
    ends = [i for m in END_MARKERS if (i := text.find(m, start)) > 0]
    return text[start:min(ends)] if ends else text[start:]


def company_title(text: str) -> str:
    """Название компании-поставщика: строка перед «N отзыв(ов)» над блоком контактов."""
    i = text.find("\nКонтактная информация")
    if i < 0:
        return ""
    before = text[:i].split("\n")
    for k in range(len(before) - 1, max(0, len(before) - 6), -1):
        if re.match(r"^\d+\s+отзыв", before[k]) and k > 0:
            return before[k - 1].strip()
    return ""


def delivery_scope(text: str) -> str:
    """Регион работы — только по явным формулировкам источника."""
    t = text.lower()
    if re.search(r"по\s+(всей\s+)?росси|любо[йм]\s+(город|регион|точк)|в\s+регионы\s+(рф|россии)|по\s+рф", t):
        return "Россия + экспорт" if re.search(r"экспорт|снг|казахстан|беларус", t) else "Россия"
    if re.search(r"экспорт|в\s+страны\s+снг", t):
        return "Экспорт"
    return ""


def parse_catalog(html: str) -> list[str]:
    """Ссылки на карточки товаров/производителей со страницы каталога."""
    soup = BeautifulSoup(html, "html.parser")
    links: list[str] = []
    for a in soup.find_all("a", href=True):
        href = a["href"].split("#")[0]
        if is_card_url(urljoin(BASE, href)):
            full = urljoin(BASE, href)
            if full not in links:
                links.append(full)
    return links


def parse_card(html: str, url: str) -> dict:
    """Разбор карточки товара или производителя в словарь поставщика."""
    soup, full = page_text(html)
    h1 = soup.find("h1")
    title = extract.clean_space(h1.get_text(" ")) if h1 else ""
    text = main_block(full, title)
    company = company_title(text)

    fields = {k: _field(text, v) for k, v in LABELS.items()}
    # «г.Москва», «г.Санкт-Петербург», «г.Ростов-на-Дону», «г.Нижний Новгород»
    city_m = re.search(r"\bг\.\s?([А-ЯЁ][а-яё]+(?:-[а-яё]+)*(?:-[А-ЯЁ][а-яё]+)?(?: [А-ЯЁ][а-яё]+)?)", text)
    moq = extract.find_moq(text)
    price, unit = extract.find_price(text)
    liquidation = extract.find_liquidation(text)

    phones = extract.find_phones(" ".join(filter(None, [fields["phone"], fields["whatsapp"]]))) \
        or extract.find_phones(text)
    emails = extract.find_emails(fields["email"] or "") or extract.find_emails(text)
    website = (fields["website"] or "").strip()
    if website and not website.startswith("http"):
        website = "https://" + website
    if website and not extract.find_websites(website):
        website = ""

    inn = None
    if fields["inn"]:
        inn = re.sub(r"\D", "", fields["inn"]) or None
    inn = inn or extract.find_inn(text)

    reg = None
    if fields["registered"]:
        d = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", fields["registered"])
        if d:
            reg = f"{d.group(3)}-{d.group(2)}-{d.group(1)}"

    warnings = []
    if inn and not extract.valid_inn(inn):
        warnings.append(f"ИНН в карточке некорректен ({inn}) — реквизиты не подтверждены")
        inn = None
    if liquidation:
        warnings.append(f"ФНС/каталог: {liquidation}")
    if not inn and not any("ИНН" in w for w in warnings):
        warnings.append("В карточке нет ИНН — проверить юрлицо")

    certs = extract.find_certificates(text)
    delivery = extract.find_delivery(text)
    m_id = CARD_RE.match(re.sub(r"^https?://(www\.)?productcenter\.ru", "", url).split("?")[0])

    return {
        "id": f"pc-{m_id.group(1)[:4]}-{m_id.group(2)}" if m_id else url,
        "name": company or (title if m_id and m_id.group(1) == "producers" else "") or fields["legal_name"] or title,
        "legal_name": fields["legal_name"] or "",
        "inn": inn or "",
        "status": "liquidated" if liquidation else ("active" if inn else "unknown"),
        "registered": reg or "",
        "categories": [],
        "products": [title] if m_id and m_id.group(1) == "products" else [],
        "city": city_m.group(1) if city_m else "",
        "region": regions.from_address(fields["address"] or "") or regions.from_city(city_m.group(1) if city_m else "") or "",
        "description": extract.clean_space(text[:600]),
        "address": fields["address"] or "",
        "phones": phones,
        "emails": emails,
        "website": website,
        "price_text": f"от {price:g} {unit}" if price is not None else ("Договорная" if "договорная" in text.lower() else ""),
        "price_from": price,
        "price_unit": unit,
        "moq_text": moq or "",
        "moq_kg": extract.moq_to_kg(moq),
        "certificates_text": "; ".join(certs),
        "has_documents": bool(certs),
        "delivery_text": "; ".join(delivery),
        "delivery_scope": delivery_scope(text),
        "extras": [],
        "warnings": warnings,
        "source_url": url,
    }
