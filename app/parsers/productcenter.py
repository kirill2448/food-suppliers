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
    soup, text = page_text(html)
    h1 = soup.find("h1")
    title = extract.clean_space(h1.get_text(" ")) if h1 else ""

    fields = {k: _field(text, v) for k, v in LABELS.items()}
    city_m = re.search(r"\bг\.\s?([А-ЯЁ][а-яё\-]+(?:[ \-][А-ЯЁ][а-яё]+)?)", text)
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
    if liquidation:
        warnings.append(f"ФНС/каталог: {liquidation}")
    if not inn:
        warnings.append("В карточке нет ИНН — проверить юрлицо")

    certs = extract.find_certificates(text)
    delivery = extract.find_delivery(text)
    m_id = CARD_RE.match(re.sub(r"^https?://(www\.)?productcenter\.ru", "", url).split("?")[0])

    return {
        "id": f"pc-{m_id.group(2)}" if m_id else url,
        "name": title,
        "legal_name": fields["legal_name"] or "",
        "inn": inn or "",
        "status": "liquidated" if liquidation else ("active" if inn else "unknown"),
        "registered": reg or "",
        "categories": [],
        "products": [title] if m_id and m_id.group(1) == "products" else [],
        "city": city_m.group(1) if city_m else "",
        "region": "",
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
        "delivery_scope": "Россия" if re.search(r"по\s+(всей\s+)?росси|любой\s+(город|регион)", text, re.I) else "",
        "extras": [],
        "warnings": warnings,
        "source_url": url,
    }
