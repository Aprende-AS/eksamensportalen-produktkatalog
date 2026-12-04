"""Build a complete ChatGPT discovery feed from Eksamensportalen's public storefront."""

import csv
import gzip
import json
import re
import sys
import time
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen

SITE = "https://eksamensportalen.no"
BRAND = "Eksamensportalen"
PLUS = SITE + "/eksamensportalen-pluss"
MEDICINE = SITE + "/medisinpakken"
FIELDS = ("item_id", "title", "description", "url", "brand", "seller_name",
          "image_url", "availability", "price", "target_countries", "store_country",
          "product_category", "is_digital", "is_eligible_search", "is_eligible_checkout")


def site_url(value):
    url = urljoin(SITE, value)
    if urlsplit(url).scheme != "https" or urlsplit(url).netloc != urlsplit(SITE).netloc:
        raise ValueError(f"Unexpected storefront URL: {url}")
    return url


def fetch(url):
    request = Request(site_url(url), headers={"User-Agent": "Eksamensportalen-Produktkatalog/1.0",
                                              "Accept-Encoding": "gzip"})
    for attempt in range(4):
        try:
            with urlopen(request, timeout=45) as response:
                site_url(response.geturl())
                body = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return body.decode("utf-8-sig")
        except (HTTPError, URLError, TimeoutError, ConnectionError) as exc:
            if isinstance(exc, HTTPError) and exc.code not in (408, 429, 500, 502, 503, 504):
                raise
            if attempt == 3:
                raise
            time.sleep(2 ** (attempt + 1))


def locations(url, root_type):
    root = ET.fromstring(fetch(url))
    namespace = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    if root.tag != namespace + root_type:
        raise ValueError(f"Invalid sitemap at {url}")
    return {site_url(loc.text) for loc in root.findall(f"./*/{namespace}loc")}


class ProductPage(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.meta = {}
        self.links = set()
        self.data = []
        self.text = []
        self.script = None
        self.canonical = None
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta":
            self.meta[attrs.get("property") or attrs.get("name")] = attrs.get("content", "")
        elif tag == "script":
            self.script = attrs.get("type", "script")
        elif tag == "a" and attrs.get("href"):
            self.links.add(attrs["href"])
        elif tag == "link" and attrs.get("rel") == "canonical":
            self.canonical = attrs["href"]

    def handle_endtag(self, tag):
        if tag == "script":
            self.script = None

    def handle_data(self, data):
        if self.script == "application/ld+json":
            node = json.loads(data)
            self.data.extend(node if isinstance(node, list) else node.get("@graph", [node]))
        elif self.script is None and data.strip():
            self.text.append(data.strip())


def product_row(group, sku, title, description, url, image, price, stock="in_stock"):
    price = Decimal(str(price))
    if not price.is_finite() or price <= 0 or price != price.quantize(Decimal(".01")):
        raise ValueError(f"Invalid price: {url}")
    if not all((sku, title, description, url, image)):
        raise ValueError(f"Incomplete product: {url}")
    return dict(item_id=f"{group}-{sku}", title=" ".join(title.split())[:150],
                description=" ".join(description.split())[:5000], url=site_url(url),
                brand=BRAND, seller_name=BRAND, image_url=site_url(image),
                availability=stock, price=f"{price:.2f} NOK", target_countries='["NO"]',
                store_country="NO", product_category={"emne": "Eksamensforberedelse",
                "dokument": "Studiemateriell", "pakke": "Eksamensforberedelse > Abonnement"}[group],
                is_digital="true", is_eligible_search="true", is_eligible_checkout="false")


def read_offer(url):
    page = ProductPage(fetch(url))
    if "noindex" in page.meta.get("robots", "").lower():
        return None
    if not page.canonical:
        raise ValueError(f"Missing canonical URL: {url}")
    canonical = site_url(page.canonical)
    text = " ".join(" ".join(page.text).split())
    if url == PLUS:
        if "/eksamensportalen-pluss/kjop" not in page.links:
            if "Eksamensportalen+ (kommer)" in text:
                return None
            raise ValueError("Cannot identify Plus checkout")
        description = page.meta["description"]
        price = re.search(r"([\d\s]+(?:[.,]\d{1,2})?)\s+kr\s+per\b", description)
        if not price:
            raise ValueError("Cannot identify the Plus subscription price")
        amount = "".join(price[1].split()).replace(",", ".")
        return product_row("pakke", "pluss", "Eksamensportalen+", description +
                           " Abonnementet fornyes automatisk til det sies opp.", canonical,
                           page.meta["og:image"], amount)

    products = [d for d in page.data if d.get("@type") == "Product"]
    if not products:
        if url.startswith(SITE + "/emner/") and any(d.get("@type") == "Course" for d in page.data):
            return None  # Published subject, but the storefront does not advertise a paid offer.
        if url == MEDICINE and "kommer" in text.lower() and "/medisinpakken/kjop" not in page.links:
            return None
        raise ValueError(f"Missing Product data: {url}")
    if len(products) != 1:
        raise ValueError(f"Ambiguous product: {url}")
    product = products[0]
    offer = product["offers"]
    if offer["priceCurrency"] != "NOK" or site_url(offer["url"]) != canonical:
        raise ValueError(f"Unexpected offer currency or URL: {url}")
    description = product["description"]
    if offer.get("description"):
        description += " " + offer["description"].rstrip(".") + "."
    if url == MEDICINE:
        group, sku = "pakke", "medisinpakken"
    elif url.startswith(SITE + "/studiemateriell/"):
        group, sku = "dokument", product["sku"]
        fee = re.search(r"\+\s*([\d.,\s]+\s*kr)\s+servicegebyr per ordre", text)
        if fee:
            description += f" Servicegebyr på {fee[1].strip()} per ordre kommer i tillegg."
        elif "servicegebyr" in text.lower():
            raise ValueError(f"Cannot identify the document service fee: {url}")
    else:
        group, sku = "emne", product["sku"]
    image = product.get("image") or page.meta.get("og:image")
    if isinstance(image, list):
        image = image[0]
    availability = offer["availability"].rsplit("/", 1)[-1]
    stock = {"InStock": "in_stock", "OutOfStock": "out_of_stock", "SoldOut": "out_of_stock",
             "PreOrder": "pre_order", "BackOrder": "backorder"}[availability]
    return product_row(group, sku, product["name"], description, canonical, image, offer["price"], stock)


def build(output):
    sitemaps = locations(SITE + "/sitemap.xml", "sitemapindex")
    subjects = SITE + "/sitemap-emner.xml"
    materials = SITE + "/sitemap-studiemateriell.xml"
    if subjects not in sitemaps:
        raise ValueError("Subject sitemap missing from index")
    urls = locations(subjects, "urlset")
    if not urls or any(not re.fullmatch(r"/emner/[^/]+", urlsplit(url).path) for url in urls):
        raise ValueError("Invalid subject sitemap")
    if materials in sitemaps:  # The marketplace may be disabled independently of courses.
        urls.update(url for url in locations(materials, "urlset")
                    if re.fullmatch(r"/studiemateriell/[^/]+", urlsplit(url).path))
    urls.update((PLUS, MEDICINE))
    by_id = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        for row in pool.map(read_offer, sorted(urls)):
            if row is None:
                continue
            existing = by_id.setdefault(row["item_id"], row)
            if existing != row:
                raise ValueError(f"Conflicting offers for {row['item_id']}")
    if not by_id:
        raise ValueError("Refusing to publish an empty snapshot")
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(by_id[key] for key in sorted(by_id))
    tmp.replace(output)
    print(f"{len(by_id)} products from {len(urls)} pages: "
          f"{dict(Counter(row['product_category'] for row in by_id.values()))}", flush=True)


if __name__ == "__main__":
    build(Path(sys.argv[1]) if len(sys.argv) > 1 else Path("public/produkter.csv"))
