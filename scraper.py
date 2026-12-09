#!/usr/bin/env python3
"""SpesaSmart - scraper delle offerte dei volantini (Valderice / Trapani).

Scrive data/offerte.json. Non va mai in crash: se un supermercato non risponde
o cambia struttura, logga l'errore e prosegue. Se un supermercato non produce
risultati vengono mantenute le sue ultime offerte ancora valide; se non c'e'
nulla in assoluto viene scritto un set di dati di esempio (fonte = "esempio").
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "data" / "offerte.json"

CITTA = ["trapani", "valderice"]

# nome normalizzato -> slug provati sui portali
CHAINS: dict[str, list[str]] = {
    "MD": ["md"],
    "Decò": ["deco"],
    "Eurospin": ["eurospin"],
    "Lidl": ["lidl"],
    "Conad": ["conad"],
    "Paghi Poco": ["paghi-poco", "paghipoco"],
}

# Pattern di URL provati in ordine. Modificabili da workflow/env senza toccare il codice:
# SPESASMART_URL_TEMPLATES="https://sito/{citta}/{slug}|https://altro/{slug}"
URL_TEMPLATES = [
    "https://www.doveconviene.it/{citta}/volantini/{slug}",
    "https://www.doveconviene.it/volantini/{slug}",
    "https://www.promoqui.it/{citta}/volantini/{slug}",
    "https://www.promoqui.it/volantini/{slug}",
]
if os.getenv("SPESASMART_URL_TEMPLATES"):
    URL_TEMPLATES = [t.strip() for t in os.environ["SPESASMART_URL_TEMPLATES"].split("|") if t.strip()]

USE_PLAYWRIGHT = os.getenv("USE_PLAYWRIGHT", "0") == "1"
REQUEST_DELAY = float(os.getenv("REQUEST_DELAY", "1.0"))
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36"
    ),
    "Accept-Language": "it-IT,it;q=0.9,en;q=0.5",
}

NAME_KEYS = ("name", "title", "productName", "product_name", "nome", "titolo", "description")
PRICE_KEYS = ("price", "currentPrice", "current_price", "offerPrice", "salePrice", "sale_price",
              "lowPrice", "prezzo", "priceValue", "price_value")
EXPIRY_KEYS = ("validThrough", "priceValidUntil", "endDate", "end_date", "validTo", "valid_to",
               "expires", "expiration_date", "expiry", "scadenza", "end")
UNIT_KEYS = ("unitPrice", "unit_price", "pricePerUnit", "price_per_unit", "referencePrice",
             "prezzo_unita", "prezzoAlKg")
IMAGE_KEYS = ("image", "imageUrl", "image_url", "thumbnail", "thumbnailUrl", "thumbnail_url", "img")

log = logging.getLogger("spesasmart")


# --------------------------------------------------------------------------- utilita'
def to_float(value: Any) -> float | None:
    if value is None or isinstance(value, (bool, dict, list)):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = re.sub(r"[^\d,.\-]", "", str(value))
    if not s:
        return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def clean(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def normalize_date(value: Any, today: date | None = None) -> str | None:
    """Restituisce una data ISO (YYYY-MM-DD) oppure None."""
    if not value:
        return None
    s = str(value)
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = re.search(r"(\d{1,2})[/.\-](\d{1,2})(?:[/.\-](\d{2,4}))?", s)
    if m:
        today = today or date.today()
        day, month = int(m.group(1)), int(m.group(2))
        year = int(m.group(3)) if m.group(3) else today.year
        if year < 100:
            year += 2000
        try:
            d = date(year, month, day)
        except ValueError:
            return None
        if not m.group(3) and (today - d).days > 180:
            d = date(year + 1, month, day)
        return d.isoformat()
    return None


def page_expiry(soup: BeautifulSoup) -> str | None:
    text = soup.get_text(" ", strip=True)
    m = re.search(r"(?:fino al|valido fino al|scade il|al)\s+(\d{1,2}[/.]\d{1,2}(?:[/.]\d{2,4})?)", text, re.I)
    return normalize_date(m.group(1)) if m else None


UNIT_RE = re.compile(r"(\d{1,4}[.,]\d{1,2})\s*€?\s*/\s*(kg|l|lt|litro|pz|hg|100\s?g|100\s?ml)\b", re.I)


def format_unit(text: str) -> str | None:
    m = UNIT_RE.search(text or "")
    if not m:
        return None
    unit = m.group(2).lower().replace("litro", "l").replace("lt", "l")
    return f"€ {m.group(1).replace('.', ',')}/{unit}"


def first_str(d: dict, keys: tuple[str, ...]) -> str | None:
    for k in keys:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return clean(v)
    return None


def image_from(value: Any) -> str | None:
    if isinstance(value, str) and value.startswith(("http://", "https://", "//")):
        return "https:" + value if value.startswith("//") else value
    if isinstance(value, list) and value:
        return image_from(value[0])
    if isinstance(value, dict):
        return image_from(value.get("url") or value.get("src"))
    return None


def walk(obj: Any) -> Iterator[dict]:
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk(v)


# --------------------------------------------------------------------------- estrattori
def product_from_dict(d: dict) -> dict | None:
    name = first_str(d, NAME_KEYS)
    if not name or len(name) < 3 or len(name) > 160 or name.startswith("http"):
        return None
    price = None
    for k in PRICE_KEYS:
        if k in d:
            price = to_float(d[k])
            if price:
                break
    if price is None and d.get("offers"):
        offers = d["offers"]
        o = offers[0] if isinstance(offers, list) and offers else offers
        if isinstance(o, dict):
            price = to_float(o.get("price") if o.get("price") is not None else o.get("lowPrice"))
            if not d.get("validThrough") and o.get("priceValidUntil"):
                d = {**d, "validThrough": o["priceValidUntil"]}
    if price is None:
        return None
    brand = d.get("brand") or d.get("marca")
    if isinstance(brand, dict):
        brand = brand.get("name")
    unit = None
    for k in UNIT_KEYS:
        if d.get(k):
            unit = format_unit(str(d[k])) or clean(d[k])
            break
    if not unit:
        unit = format_unit(name + " " + str(d.get("description", "")))
    image = None
    for k in IMAGE_KEYS:
        image = image_from(d.get(k))
        if image:
            break
    expiry = None
    for k in EXPIRY_KEYS:
        expiry = normalize_date(d.get(k))
        if expiry:
            break
    return {"prodotto": name, "marca": clean(brand) if isinstance(brand, str) and brand.strip() else None,
            "prezzo": price, "prezzo_unita": unit, "scadenza": expiry, "immagine_url": image}


def extract_json_blobs(soup: BeautifulSoup) -> list[Any]:
    blobs: list[Any] = []
    for tag in soup.find_all("script"):
        t = (tag.get("type") or "").lower()
        raw = tag.string or tag.get_text() or ""
        raw = raw.strip()
        if not raw:
            continue
        if t in ("application/ld+json", "application/json") or tag.get("id") == "__NEXT_DATA__":
            try:
                blobs.append(json.loads(raw))
            except ValueError:
                continue
        elif raw.startswith(("window.__", "self.__")) and "=" in raw:
            candidate = raw.split("=", 1)[1].strip().rstrip(";")
            try:
                blobs.append(json.loads(candidate))
            except ValueError:
                continue
    return blobs


def extract_from_json(soup: BeautifulSoup) -> list[dict]:
    found = []
    for blob in extract_json_blobs(soup):
        for d in walk(blob):
            p = product_from_dict(d)
            if p:
                found.append(p)
    return found


def extract_from_html(soup: BeautifulSoup) -> list[dict]:
    found = []
    price_re = re.compile(r"€\s*(\d{1,4}[.,]\d{2})|(\d{1,4}[.,]\d{2})\s*€")
    cls = re.compile(r"(product|offer|offerta|prodotto|item|card)", re.I)
    for el in soup.find_all(attrs={"class": cls}):
        text = clean(el.get_text(" ", strip=True))
        if not 5 < len(text) < 400 or text.count("€") > 3:
            continue
        m = price_re.search(text)
        if not m:
            continue
        price = to_float(m.group(1) or m.group(2))
        if price is None:
            continue
        head = el.find(["h1", "h2", "h3", "h4", "h5", "strong", "b"]) or el.find(
            attrs={"class": re.compile(r"(title|name|nome|titolo)", re.I)})
        name = clean(head.get_text(" ", strip=True)) if head else ""
        if not name or price_re.search(name):
            name = clean(price_re.sub("", text))[:90]
        if len(name) < 3:
            continue
        img = el.find("img")
        image = None
        if img:
            image = image_from(img.get("src") or img.get("data-src") or "")
        found.append({"prodotto": name, "marca": None, "prezzo": price, "prezzo_unita": format_unit(text),
                      "scadenza": None, "immagine_url": image})
    return found


def parse_page(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    products = extract_from_json(soup) or extract_from_html(soup)
    default_expiry = page_expiry(soup)
    for p in products:
        if not p["scadenza"]:
            p["scadenza"] = default_expiry
    return products


# --------------------------------------------------------------------------- rete
class Renderer:
    """Browser headless creato solo se serve (contenuti dinamici)."""

    def __init__(self) -> None:
        self._pw = None
        self._browser = None

    def render(self, url: str) -> str | None:
        try:
            if self._browser is None:
                from playwright.sync_api import sync_playwright
                self._pw = sync_playwright().start()
                self._browser = self._pw.chromium.launch(headless=True)
            page = self._browser.new_page(user_agent=HEADERS["User-Agent"], locale="it-IT")
            try:
                page.goto(url, wait_until="networkidle", timeout=45000)
                page.wait_for_timeout(1500)
                return page.content()
            finally:
                page.close()
        except Exception as exc:  # noqa: BLE001
            log.warning("Rendering Playwright fallito per %s: %s", url, exc)
            return None

    def close(self) -> None:
        try:
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:  # noqa: BLE001
            pass


def fetch(url: str) -> str | None:
    try:
        r = requests.get(url, headers=HEADERS, timeout=25)
    except requests.RequestException as exc:
        log.warning("Errore di rete su %s: %s", url, exc)
        return None
    if r.status_code != 200:
        log.info("HTTP %s su %s", r.status_code, url)
        return None
    return r.text


def scrape_chain(chain: str, slugs: list[str], renderer: Renderer | None, errors: list[str]) -> list[dict]:
    for template in URL_TEMPLATES:
        for slug in slugs:
            cities = CITTA if "{citta}" in template else [""]
            for citta in cities:
                url = template.format(citta=citta, slug=slug)
                time.sleep(REQUEST_DELAY)
                html = fetch(url)
                if html is None:
                    continue
                products = parse_page(html)
                if not products and renderer is not None:
                    rendered = renderer.render(url)
                    if rendered:
                        products = parse_page(rendered)
                if products:
                    log.info("%s: %d prodotti da %s", chain, len(products), url)
                    return products
                log.info("%s: nessun prodotto riconosciuto su %s", chain, url)
    errors.append(f"{chain}: nessuna offerta trovata (selettori/URL da tarare)")
    return []


# --------------------------------------------------------------------------- record e output
def make_record(chain: str, raw: dict) -> dict | None:
    name = clean(raw.get("prodotto"))
    price = raw.get("prezzo")
    if not name or price is None or not 0.05 <= float(price) <= 500:
        return None
    price = round(float(price), 2)
    uid = hashlib.sha1(f"{chain}|{name.lower()}|{price:.2f}".encode()).hexdigest()[:12]
    return {
        "id": uid,
        "supermercato": chain,
        "prodotto": name,
        "marca": raw.get("marca"),
        "prezzo": price,
        "prezzo_unita": raw.get("prezzo_unita"),
        "scadenza": raw.get("scadenza"),
        "immagine_url": raw.get("immagine_url"),
    }


def is_active(rec: dict, today: date) -> bool:
    s = rec.get("scadenza")
    if not s:
        return True
    try:
        return date.fromisoformat(str(s)[:10]) >= today
    except ValueError:
        return True


def sample_offers() -> list[dict]:
    fine = (date.today() + timedelta(days=7)).isoformat()
    rows = [
        ("MD", "Olio extravergine di oliva 1 L", "Bono", 5.99, "€ 5,99/l"),
        ("MD", "Caffè macinato 250 g", "Lavazza", 2.49, "€ 9,96/kg"),
        ("MD", "Tonno all'olio d'oliva 3x80 g", "Rio Mare", 3.99, "€ 16,63/kg"),
        ("Decò", "Olio extravergine di oliva 1 L", "Monini", 6.49, "€ 6,49/l"),
        ("Decò", "Pasta di semola 500 g", "De Cecco", 0.99, "€ 1,98/kg"),
        ("Eurospin", "Olio extravergine di oliva 1 L", "Oliveto", 5.79, "€ 5,79/l"),
        ("Eurospin", "Tonno al naturale 3x80 g", "Campomar", 2.99, "€ 12,46/kg"),
        ("Lidl", "Caffè in capsule 10 pz", "Bellarom", 1.99, None),
        ("Lidl", "Olio extravergine di oliva 1 L", "Primadonna", 6.29, "€ 6,29/l"),
        ("Conad", "Passata di pomodoro 700 g", "Mutti", 1.29, "€ 1,84/kg"),
        ("Conad", "Caffè macinato 250 g", "Illy", 4.49, "€ 17,96/kg"),
        ("Paghi Poco", "Tonno all'olio d'oliva 3x80 g", "Nostromo", 3.49, "€ 14,54/kg"),
        ("Paghi Poco", "Latte UHT intero 1 L", None, 1.09, "€ 1,09/l"),
        ("Paghi Poco", "Olio extravergine di oliva 1 L", "Dante", 6.99, "€ 6,99/l"),
    ]
    out = []
    for chain, name, brand, price, unit in rows:
        rec = make_record(chain, {"prodotto": name, "marca": brand, "prezzo": price,
                                  "prezzo_unita": unit, "scadenza": fine, "immagine_url": None})
        if rec:
            out.append(rec)
    return out


def load_previous() -> dict | None:
    try:
        return json.loads(OUTPUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    today = date.today()
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    previous = load_previous() or {}
    prev_meta = previous.get("metadata", {}) if isinstance(previous, dict) else {}
    prev_offers = previous.get("offerte", []) if isinstance(previous, dict) else []
    prev_real = prev_meta.get("fonte") in ("live", "misto", "cache")

    errors: list[str] = []
    live: dict[str, list[dict]] = {}
    renderer = Renderer() if USE_PLAYWRIGHT else None
    try:
        for chain, slugs in CHAINS.items():
            try:
                raw_products = scrape_chain(chain, slugs, renderer, errors)
            except Exception as exc:  # noqa: BLE001 - mai crashare
                log.exception("Errore inatteso su %s", chain)
                errors.append(f"{chain}: {exc}")
                raw_products = []
            seen: set[str] = set()
            recs = []
            for raw in raw_products:
                rec = make_record(chain, raw)
                if rec and rec["id"] not in seen and is_active(rec, today):
                    seen.add(rec["id"])
                    recs.append(rec)
            if recs:
                live[chain] = recs
    finally:
        if renderer:
            renderer.close()

    offers: list[dict] = [r for recs in live.values() for r in recs]
    carried = 0
    if prev_real:
        for rec in prev_offers:
            if rec.get("supermercato") not in live and is_active(rec, today):
                offers.append(rec)
                carried += 1

    if live and len(live) == len(CHAINS):
        fonte, aggiornato = "live", now_iso
    elif live:
        fonte, aggiornato = "misto", now_iso
    elif offers:
        fonte, aggiornato = "cache", prev_meta.get("ultimo_aggiornamento", now_iso)
    else:
        offers, fonte, aggiornato = sample_offers(), "esempio", now_iso
        log.warning("Nessuna offerta reale disponibile: scritti dati di esempio.")

    offers.sort(key=lambda r: (str(r.get("supermercato")), float(r.get("prezzo", 0))))
    payload = {
        "metadata": {
            "ultimo_aggiornamento": aggiornato,
            "ultimo_controllo": now_iso,
            "fonte": fonte,
            "zona": "Valderice / Trapani (91019 / 91100)",
            "supermercati_aggiornati": sorted(live.keys()),
            "totale_offerte": len(offers),
            "errori": errors,
        },
        "offerte": offers,
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUTPUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(OUTPUT)
    log.info("Scritto %s: %d offerte (fonte=%s, mantenute dal precedente=%d, errori=%d)",
             OUTPUT, len(offers), fonte, carried, len(errors))
    return 0


if __name__ == "__main__":
    sys.exit(main())
