import requests
from bs4 import BeautifulSoup
from concurrent.futures import ThreadPoolExecutor, as_completed
import xml.etree.ElementTree as ET
import logging
import csv
import time
from typing import List, Dict, Optional
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import unicodedata
from urllib.parse import urlparse
import os

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/127.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://www.autocentrum.pl/",
    "Connection": "keep-alive",
}
MAX_WORKERS = 10
TIMEOUT = 15

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BRANDS_WANTED = {
    "alfa-romeo",
    "aston-martin",
    "audi",
    "bentley",
    "bmw",
    "citroen",
    "cupra",
    "dacia",
    "ds",
    "ferrari",
    "fiat",
    "ford",
    "honda",
    "hyundai",
    "jaguar",
    "jeep",
    "kia",
    "lamborghini",
    "land-rover",
    "lexus",
    "maserati",
    "mazda",
    "mercedes",
    "mini",
    "mitsubishi",
    "nissan",
    "opel",
    "peugeot",
    "porsche",
    "renault",
    "rolls-royce",
    "seat",
    "skoda",
    "subaru",
    "suzuki",
    "tesla",
    "toyota",
    "volkswagen",
    "volvo"
}

PROCESSED_FILE = "pobrane.txt"

def load_processed() -> set:
    if not os.path.exists(PROCESSED_FILE):
        return set()
    with open(PROCESSED_FILE, "r", encoding="utf-8") as f:
        return set(line.strip() for line in f if line.strip())

def save_processed(urls: List[str]):
    with open(PROCESSED_FILE, "a", encoding="utf-8") as f:
        for u in urls:
            f.write(u + "\n")


def extract_vehicle_name(soup: BeautifulSoup) -> Optional[str]:
    h1 = soup.select_one("h1")
    if h1 and h1.get_text(strip=True):
        return h1.get_text(strip=True)

    og = soup.select_one('meta[property="og:title"]')
    if og and og.get("content"):
        return og["content"].strip()

    crumb = soup.select(".breadcrumbs li, nav.breadcrumbs li")
    if crumb:
        last = crumb[-1].get_text(strip=True)
        if last:
            return last

    title = soup.select_one("title")
    if title and title.get_text(strip=True):
        return title.get_text(strip=True)

    return None


def to_slug(name: str) -> str:
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    s = s.strip().lower().replace(" ", "-")
    while "--" in s:
        s = s.replace("--", "-")
    return s

BRAND_SLUGS_WANTED = {to_slug(b) for b in BRANDS_WANTED}

def get_brand_slug_from_url(u: str) -> Optional[str]:
    path = urlparse(u).path.strip("/").split("/")
    try:
        i = path.index("dane-techniczne")
    except ValueError:
        return None
    if len(path) > i + 1:
        return path[i + 1].strip().lower()
    return None

def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS)
    retry = Retry(
        total=5,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "HEAD"),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=50, pool_maxsize=50)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    return s

SESSION = make_session()

def fetch_sitemap_urls(sitemap_url: str) -> List[str]:
    urls: List[str] = []
    try:
        r = SESSION.get(sitemap_url, timeout=TIMEOUT)
        r.raise_for_status()
        root = ET.fromstring(r.content)
        ns = {"ns": "http://www.sitemaps.org/schemas/sitemap/0.9"}
        for url in root.findall("ns:url", ns):
            loc = url.find("ns:loc", ns)
            if loc is not None and loc.text:
                urls.append(loc.text.strip())
        logging.info(f"Znaleziono {len(urls)} adresów w sitemapie")
    except Exception as e:
        logging.error(f"Błąd przy pobieraniu sitemap: {e}")
    return urls


def fetch_url(url: str) -> Optional[str]:
    try:
        r = SESSION.get(url, timeout=TIMEOUT)
        r.raise_for_status()
        logging.info(f"Pobrano: {url}")
        return r.text
    except Exception as e:
        logging.error(f"Błąd przy {url}: {e}")
        return None


def clean_text(s: Optional[str]) -> Optional[str]:
    if s is None:
        return None
    s = s.replace("\xa0", " ").strip()
    while "  " in s:
        s = s.replace("  ", " ")
    return s

def parse_tech_data(html: str, url: str) -> Optional[Dict[str, Optional[str]]]:
    soup = BeautifulSoup(html, "lxml")
    rows = soup.select("div.dt-row")
    if not rows:
        logging.info(f"Brak wierszy dt-row w {url}")
        return None

    vehicle_name = extract_vehicle_name(soup)

    data: Dict[str, Optional[str]] = {}
    if vehicle_name:
        data["pojazd"] = vehicle_name
    data["url"] = url
    for row in rows:
        if "no-value" in row.get("class", []):
            continue

        key = row.select_one("div.dt-row__text")
        label = key.get("data-label").strip() if key and key.has_attr("data-label") else None

        if not label:
            label_div = row.select_one("div.dt-row__text__content")
            label = clean_text(label_div.get_text(strip=True)) if label_div else None

        if not label:
            continue

        val_span = row.select_one("span.dt-param-value")
        value = clean_text(val_span.get_text(strip=True)) if val_span else None
        if value in (None, ""):
            continue

        data[label] = value

    return data if len(data) > 1 else None


def scrape_many(urls: List[str]) -> List[Dict[str, Optional[str]]]:
    results: List[Dict[str, Optional[str]]] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_to_url = {executor.submit(fetch_url, url): url for url in urls}
        for future in as_completed(future_to_url):
            url = future_to_url[future]
            html = future.result()
            if html:
                data = parse_tech_data(html, url)
                if data:
                    results.append(data)

    return results


def save_to_csv(data: List[Dict[str, Optional[str]]], filename: str = "dane_techniczne.csv"):
    if not data:
        logging.info("Brak danych do zapisania.")
        return

    all_keys = set().union(*data)
    ordered_keys = ["url"] + sorted(k for k in all_keys if k != "url")

    with open(filename, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=ordered_keys)
        writer.writeheader()
        writer.writerows(data)
    logging.info(f"Dane zapisane do {filename}")


def chunked(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i+n]

if __name__ == "__main__":
    processed = load_processed()
    sitemap = "https://www.autocentrum.pl/sitemap/daneTechniczne.xml"
    urls = fetch_sitemap_urls(sitemap)

    urls = [
        u for u in urls
        if get_brand_slug_from_url(u) in BRAND_SLUGS_WANTED
           and "silnik" in u.lower()
    ]
    urls = sorted(set(urls))
    logging.info(f"Po filtracji marek zostało {len(urls)} linków")

    urls = [u for u in urls if u not in processed]
    logging.info(f"Po odfiltrowaniu już pobranych: {len(urls)} linków pozostało do pobrania")

    BATCH_SIZE = 800
    total = 0
    for i, part in enumerate(chunked(urls, BATCH_SIZE), start=1):
        logging.info(f"Batch {i}: {len(part)} URL-i")
        data = scrape_many(part)
        total += len(data)
        save_to_csv(data, filename=f"dane_techniczne_batch_{i}.csv")
        save_processed(part)
        time.sleep(2)

    logging.info(f"KONIEC. Zebrano łącznie rekordów: {total}")

