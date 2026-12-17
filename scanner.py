"""Sneaker deal scanner. Single file: scans stores, checks resale prices, applies coupons, writes deals.json."""
from dataclasses import dataclass, field, asdict
import re
import json, time, pathlib
import requests
import sqlite3, time
import os, requests
import html as htmllib, json, re
import csv, io
import json, os, re
from urllib.parse import quote, urljoin
import csv, pathlib
import os
import json, os, re, time
import json, re, sys, time, pathlib, yaml, threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
from urllib.parse import quote

# ---- models --------------------------------------------
@dataclass
class Offer:
    store: str
    title: str
    url: str
    price: float
    compare_at: float          # original / "was" price; 0 if not on sale
    sku: str = ""              # style code, e.g. DD1391-100 (best key for matching)
    brand: str = ""
    sizes: list = field(default_factory=list)
    image: str = ""
    kind: str = ""             # the store's own product type, e.g. "Footwear"

    @property
    def discount_pct(self):
        return round((1 - self.price / self.compare_at) * 100) if self.compare_at > self.price else 0

@dataclass
class Resale:
    last_sale: float = 0.0
    avg_30d: float = 0.0
    sales_30d: int = 0         # -1 means unknown (the data source has no sales counts)
    lowest_ask: float = 0.0
    verified: bool = True      # False when matched by name instead of exact style code

    @property
    def value(self):
        # conservative: the lowest of recent average, last sale and the current lowest ask
        vals = [v for v in (self.avg_30d, self.last_sale, self.lowest_ask) if v > 0]
        return min(vals) if vals else 0.0

def to_dict(o):
    return asdict(o)


# ---- skus ----------------------------------------------
# Common style-code shapes: Nike/Jordan DD1391-100, Adidas IG1234 / GW1234, NB U990TG6, ASICS 1201A019-020
PATTERNS = [
    r"\b[A-Z]{2}\d{4}-\d{3}\b",
    r"\b[A-Z]{1,2}\d{4,5}[A-Z]?\b",
    r"\b\d{4}[A-Z]\d{3}-\d{3}\b",
]
def find_sku(*texts):
    blob = " ".join(t for t in texts if t).upper()
    for p in PATTERNS:
        m = re.search(p, blob)
        if m:
            return m.group(0)
    return ""

def norm(sku):
    return re.sub(r"[^A-Z0-9]", "", (sku or "").upper())


# ---- http ----------------------------------------------
UA = "Mozilla/5.0 (compatible; PersonalDealScanner/1.0)"
_last = {}
_lock = threading.Lock()
DELAY = 1.5     # seconds between requests to the same website

def get_json(url, headers=None, delay=None):
    delay = DELAY if delay is None else delay
    if url.startswith("file:"):
        p = pathlib.Path(url[5:].split("?")[0])
        try:
            return json.loads(p.read_text()) if p.exists() else None
        except ValueError:
            return None
    host = url.split("/")[2]
    with _lock:                                  # one website at a time gets polite spacing, even with many threads
        t = max(_last.get(host, 0) + delay, time.time())
        _last[host] = t
    if t > time.time():
        time.sleep(t - time.time())
    try:
        r = requests.get(url, headers={"User-Agent": UA, **(headers or {})}, timeout=20)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:                            # blocked, timeout, or not JSON
        return None

def get_text(url, headers=None):
    if url.startswith("file:"):
        return pathlib.Path(url[5:]).read_text()
    r = requests.get(url, headers={"User-Agent": UA, **(headers or {})}, timeout=60)
    r.raise_for_status()
    return r.text


# ---- scoring -------------------------------------------
def profit(buy, resale_value, c, buy_shipping=0.0):
    """Net profit if you buy at `buy` and sell at `resale_value` after marketplace costs."""
    cost = buy * (1 + c["sales_tax"]) + buy_shipping
    net_sale = resale_value * (1 - c["seller_fee_pct"]) - c["seller_flat_fee"] - c["shipping"]
    return round(net_sale - cost, 2), round((net_sale - cost) / cost * 100, 1) if cost else 0

def score(roi, sales_30d, discount, reliability):
    s = min(max(roi, 0) / 60, 1) * 45        # return on money
    s += 15 if sales_30d < 0 else min(sales_30d / 40, 1) * 30   # how fast it sells (neutral when unknown)
    s += min(discount / 50, 1) * 15           # depth of sale
    s += reliability                          # 0-10 per store
    return round(s)


# ---- db ------------------------------------------------
def connect(path):
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS seen(url TEXT PRIMARY KEY, price REAL, first_seen REAL,
                  last_seen REAL, alerted_price REAL)""")
    return db

def is_new_or_dropped(db, url, price):
    row = db.execute("SELECT price, alerted_price FROM seen WHERE url=?", (url,)).fetchone()
    now = time.time()
    if row is None:
        db.execute("INSERT INTO seen VALUES(?,?,?,?,NULL)", (url, price, now, now))
        return True
    db.execute("UPDATE seen SET price=?, last_seen=? WHERE url=?", (price, now, url))
    return row[1] is None or price < row[1] - 0.5

def mark_alerted(db, url, price):
    db.execute("UPDATE seen SET alerted_price=? WHERE url=?", (price, url))


# ---- alerts --------------------------------------------
def push(cfg, deals):
    """Push via ntfy.sh (free, install the ntfy app, subscribe to your topic). Set NTFY_TOPIC or config."""
    topic = os.environ.get("NTFY_TOPIC") or cfg.get("ntfy_topic")
    if not topic or not deals:
        return False
    lines = [f"{d['title']} · ${d['price']:.0f} at {d['store']} · +${d['profit']:.0f} ({d['roi']:.0f}% ROI)" for d in deals[:8]]
    body = "\n".join(lines) + (f"\n+{len(deals)-8} more" if len(deals) > 8 else "")
    requests.post(f"https://ntfy.sh/{topic}", data=body.encode(), timeout=15,
                  headers={"Title": f"{len(deals)} profitable sneaker deal(s)", "Click": deals[0]["url"]})
    return True


# ---- coupons -------------------------------------------
STOP = {"FREE", "SHIPPING", "CHECKOUT", "ORDER", "ORDERS", "ONLINE", "TODAY", "SAVE", "ONLY", "SALE",
        "OFF", "MEMBERS", "EMAIL", "ENTER", "APPLIED", "AUTOMATICALLY", "DISCOUNT", "PROMO", "CODE", "WITH"}
CODE_RES = [
    re.compile(r"\b(?:promo\s+|coupon\s+|discount\s+)?code\s*[:\-]?\s*[\"'“”‘’]?([A-Za-z0-9_]{4,20})\b", re.I),
    re.compile(r"\buse\s+[\"'“”‘’]?([A-Z0-9]{4,20})\b"),
]
AMOUNT = re.compile(r"\$\s?(\d+(?:\.\d+)?)\s*off", re.I)
PCT = re.compile(r"(\d{1,2})\s*%\s*off", re.I)
SPLIT = re.compile(r"[|•!]|\.\s")
MIN = re.compile(r"(?:over|orders?\s+of|minimum|min\.?|spend)\s*\$\s?(\d+)|\$\s?(\d+)\s*\+", re.I)

def visible_text(page):
    page = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", page, flags=re.S | re.I)
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", page)))

def script_text(page):
    """Banner text that themes and apps keep inside <script> JSON rather than in the visible HTML."""
    out = []
    for m in re.finditer(r"<script[^>]*>(.*?)</script>", page, re.S | re.I):
        for raw in re.findall(r'"((?:[^"\\]|\\.){10,300})"', m.group(1)):
            if re.search(r"code", raw, re.I) and re.search(r"off", raw, re.I):
                try:
                    raw = json.loads('"' + raw + '"')
                except ValueError:
                    pass
                out.append(visible_text(raw))
    return " | ".join(out)

INFER = [re.compile(r"(?<![0-9])(\d{1,2})(?:OFF|PCT|PERCENT)"), re.compile(r"(?:OFF|SAVE)(\d{1,2})(?![0-9])")]

def inferred_pct(code):
    for rx in INFER:
        m = rx.search(code.upper())
        if m and 5 <= int(m.group(1)) <= 60:
            return float(m.group(1))
    return 0.0

def segment(text, a, b):
    """The banner phrase around a match, bounded by | . ! so one code never borrows another's amount."""
    start = max([d.end() for d in SPLIT.finditer(text, 0, a)] or [0])
    nxt = SPLIT.search(text, b)
    return text[start: nxt.start() if nxt else len(text)]

def parse(text):
    found = {}
    for rx in CODE_RES:
        for m in rx.finditer(text):
            raw = m.group(1)
            code = raw.upper()
            if code in STOP or not re.search(r"[A-Z]", code) or not (raw == code or re.search(r"\d", raw)):
                continue
            win = segment(text, m.start(), m.end())
            amt, pct, mn = AMOUNT.search(win), PCT.search(win), MIN.search(win)
            c = {"code": code, "auto": True}
            if amt:
                c["amount"] = float(amt.group(1))
            elif pct and int(pct.group(1)) <= 60:
                c["pct"] = float(pct.group(1))
            elif inferred_pct(code):
                c["pct"] = inferred_pct(code)       # e.g. 25OFF
            else:
                continue
            if mn:
                c["min_spend"] = float(mn.group(1) or mn.group(2))
            found.setdefault(code, c)
    return list(found.values())

def pages_to_read(store):
    base = (store.get("homepage_url") or store.get("base_url") or "").rstrip("/")
    pages = [store.get("homepage_url") or base or (store.get("pages") or [""])[0]]
    if store.get("type") == "shopify" and not store.get("homepage_url"):
        pages.append(f"{base}/collections/{store.get('collection', 'sale')}")   # sale pages often carry their own banner
    pages += store.get("coupon_pages", [])                                      # any extra page you want checked
    return [p for p in pages if p]

def detect(store):
    """Coupons currently advertised on this store's pages; [] on any failure."""
    texts = []
    for url in pages_to_read(store):
        try:
            tpl = store.get("fetch_url")
            if tpl and not store.get("homepage_url"):
                from urllib.parse import quote
                import os
                url = tpl.format(url=quote(url, safe=""), key=os.environ.get(store.get("api_key_env", "SCRAPER_API_KEY"), ""))
            page = get_text(url)
            texts += [visible_text(page), script_text(page)]
        except Exception:
            continue
    return parse(" | ".join(t for t in texts if t))

def add_auto_coupons(cfg):
    stores = [s for s in cfg["stores"] if s["type"] != "feed" and s.get("auto_coupons", True) and not s.get("unreadable")]
    with ThreadPoolExecutor(max_workers=cfg.get("workers", 8)) as ex:
        results = list(ex.map(detect, stores))
    for s, found in zip(stores, results):
        known = {c["code"] for c in s.get("coupons", [])}
        s["coupons"] = s.get("coupons", []) + [c for c in found if c["code"] not in known]
        if found:
            print(f"  {s['name']}: banner codes " + ", ".join(c["code"] for c in found))


# ---- sources/shopify -----------------------------------
def scan_shopify(cfg):
    name = cfg["name"]
    tpl = cfg.get("products_url") or cfg["base_url"].rstrip("/") + "/collections/{collection}/products.json?limit=250&page={page}"
    collection = cfg.get("collection", "sale")
    out, seen_handles = [], set()
    for page in range(1, cfg.get("max_pages", 4) + 1):
        data = get_json(tpl.format(collection=collection, page=page))
        prods = [p for p in ((data or {}).get("products") or []) if p.get("handle") not in seen_handles]
        if not prods:
            break
        seen_handles.update(p.get("handle") for p in prods)
        for p in prods:
            sizes, price, was = [], None, 0.0
            for v in p.get("variants", []):
                if not v.get("available"):
                    continue
                vp = float(v["price"])
                price = vp if price is None else min(price, vp)
                cmp_ = float(v.get("compare_at_price") or 0)
                was = max(was, cmp_)
                sizes.append(str(v.get("option1") or v.get("title")))
            if price is None:
                continue
            body = re.sub("<[^>]+>", " ", p.get("body_html") or "")
            sku = find_sku(p.get("title"), " ".join(p.get("tags") or []), body,
                           " ".join(str(v.get("sku") or "") for v in p.get("variants", [])))
            handle = p.get("handle", "")
            imgs = p.get("images") or []
            out.append(Offer(store=name, title=p["title"], url=cfg["base_url"].rstrip("/") + "/products/" + handle,
                             price=price, compare_at=was, sku=sku, brand=p.get("vendor", ""),
                             sizes=sizes, image=imgs[0]["src"] if imgs else "", kind=p.get("product_type") or ""))
    return out


# ---- sources/feed --------------------------------------
def scan_feed(cfg):
    m = cfg["columns"]
    rows = csv.DictReader(io.StringIO(get_text(cfg["feed_url"])))
    out = []
    for r in rows:
        try:
            price = float(r[m["price"]] or 0)
            was = float(r.get(m.get("was", ""), 0) or 0)
        except ValueError:
            continue
        if price <= 0:
            continue
        sku = r.get(m.get("sku", ""), "") or find_sku(r.get(m["title"]))
        out.append(Offer(store=cfg["name"], title=r[m["title"]], url=r[m["url"]], price=price,
                         compare_at=was, sku=sku, brand=r.get(m.get("brand", ""), ""),
                         image=r.get(m.get("image", ""), "")))
    return out


# ---- sources/scrape ------------------------------------
NAME_KEYS = ("name", "title", "productName", "displayName")
PRICE_KEYS = ("salePrice", "currentPrice", "price", "priceNow", "finalPrice", "nowPrice")
WAS_KEYS = ("listPrice", "originalPrice", "fullPrice", "wasPrice", "regularPrice", "msrp", "compareAtPrice", "initialPrice", "priceWas")
URL_KEYS = ("url", "pdpUrl", "productUrl", "link", "canonicalUrl", "href")
SKU_KEYS = ("styleColor", "styleCode", "styleNumber", "modelNumber", "mpn", "sku", "productCode")
IMG_KEYS = ("image", "imageUrl", "thumbnail", "src")

def num(v):
    """Turn 99.99, "$99.99", or {"value": 99.99} / {"currentPrice": ...} into a float (0 if unknown)."""
    if isinstance(v, bool) or v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        m = re.search(r"\d[\d,]*\.?\d*", v)
        return float(m.group(0).replace(",", "")) if m else 0.0
    if isinstance(v, dict):
        for k in PRICE_KEYS + ("value", "amount"):
            if k in v and num(v[k]):
                return num(v[k])
    return 0.0

def first(d, keys):
    for k in keys:
        if k in d and d[k] not in (None, "", {}):
            return d[k]
    return None

def blobs(html):
    for m in re.finditer(r"<script[^>]*>(.*?)</script>", html, re.S | re.I):
        txt = m.group(1).strip()
        if txt[:1] in "{[":
            try:
                yield json.loads(txt)
            except ValueError:
                pass

def walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v)

def offers_from_html(html, store, base_url):
    out, seen = [], set()
    for blob in blobs(html):
        for d in walk(blob):
            name = first(d, NAME_KEYS)
            if not isinstance(name, str):
                continue
            offers = d.get("offers")
            if isinstance(offers, list) and offers:
                offers = offers[0]
            src = offers if isinstance(offers, dict) else d
            pv = first(src, PRICE_KEYS)
            price = num(pv)
            was = num(first(src, WAS_KEYS)) or (num(first(pv, WAS_KEYS)) if isinstance(pv, dict) else 0)
            if price <= 0:
                continue
            link = first(d, URL_KEYS) or first(src, URL_KEYS)
            link = urljoin(base_url, link) if isinstance(link, str) else base_url
            sku = first(d, SKU_KEYS)
            sku = sku if isinstance(sku, str) and re.search(r"\d", sku) else find_sku(name, link)
            key = (link, price)
            if key in seen:
                continue
            seen.add(key)
            img = first(d, IMG_KEYS)
            brand = d.get("brand")
            out.append(Offer(store=store, title=name, url=link, price=price, compare_at=was, sku=sku or "",
                             brand=brand.get("name", "") if isinstance(brand, dict) else (brand or ""),
                             image=img if isinstance(img, str) else ""))
    return out

def scan_scrape(cfg):
    key = os.environ.get(cfg.get("api_key_env", "SCRAPER_API_KEY"), "")
    out = []
    for page_url in cfg["pages"]:
        for page in range(1, cfg.get("max_pages", 3) + 1):
            url = page_url.format(page=page) if "{page}" in page_url else page_url
            tpl = cfg.get("fetch_url", "{url}")
            fetch = tpl.format(url=quote(url, safe="") if tpl != "{url}" else url, key=key)
            html = get_text(fetch)
            found = offers_from_html(html, cfg["name"], url)
            out += found
            if "{page}" not in page_url or not found:
                break
    return out


# ---- resale/csvfile ------------------------------------
class CsvProvider:
    def __init__(self, cfg, conn=None):
        self.rows = {}
        p = pathlib.Path(cfg["path"])
        if p.exists():
            for r in csv.DictReader(p.open()):
                self.rows[norm(r["sku"])] = Resale(float(r["last_sale"] or 0), float(r["avg_30d"] or 0),
                                                   int(r["sales_30d"] or 0), float(r.get("lowest_ask") or 0))
    def lookup(self, sku, title):
        return self.rows.get(norm(sku))


# ---- resale/api ----------------------------------------
FIELD_MAP = {  # your provider's JSON key -> our field
    "last_sale": "last_sale", "avg_30d": "avg_price_30d", "sales_30d": "sales_30d", "lowest_ask": "lowest_ask",
}

class ApiProvider:
    def __init__(self, cfg, conn=None):
        self.url = cfg["url"]            # e.g. https://api.example.com/v1/stockx/products?query={sku}
        self.headers = {"Authorization": os.environ.get(cfg.get("api_key_env", "RESALE_API_KEY"), "")}
        self.cache = {}

    def lookup(self, sku, title):
        key = sku or title
        if key in self.cache:
            return self.cache[key]
        data = get_json(self.url.format(sku=sku, title=title), headers=self.headers, delay=0.5)
        item = data[0] if isinstance(data, list) and data else (data or {}).get("data", [{}])[0] if data else None
        res = None
        if item:
            g = lambda k: float(item.get(FIELD_MAP[k]) or 0)
            res = Resale(g("last_sale"), g("avg_30d"), int(g("sales_30d")), g("lowest_ask"))
        self.cache[key] = res
        return res


# ---- resale/apify --------------------------------------
LAST_KEYS = ("lastSale", "last_sale", "lastSalePrice")
AVG_KEYS = ("annualAveragePrice", "averagePrice", "avgPrice", "annual_average_price", "average_price")
ASK_KEYS = ("lowestAsk", "lowest_ask")
S72_KEYS = ("salesLast72Hours", "sales72h", "salesLast72h", "sales_last_72_hours", "last72HoursSales")
ANNUAL_KEYS = ("annualSalesCount", "annual_sales_count", "salesCount")
RESALE_NAME_KEYS = ("name", "title", "productName")
NAME_STOP = {"the", "and", "mens", "womens", "men", "women", "shoe", "shoes", "sneaker", "sneakers", "nike", "adidas", "retro"}

def _fill(o, sku):
    if isinstance(o, str):
        return o.replace("{sku}", sku)
    if isinstance(o, dict):
        return {k: _fill(v, sku) for k, v in o.items()}
    if isinstance(o, list):
        return [_fill(v, sku) for v in o]
    return o

def _val(it, keys):
    for k in keys:
        v = it.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return float(v)
        if isinstance(v, str):
            m = re.search(r"\d[\d,]*\.?\d*", v)
            if m and float(m.group(0).replace(",", "")) > 0:
                return float(m.group(0).replace(",", ""))
    return 0.0

def _tokens(text, drop=""):
    text = re.sub(re.escape(drop), " ", text or "", flags=re.I) if drop else (text or "")
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) >= 2 and w not in NAME_STOP}

def pick(items, sku, title):
    """Choose the result that is the same shoe. Returns (item, verified); verified=True means the style code matched exactly."""
    n = norm(sku)
    if n:
        for it in items:
            if norm(str(it.get("styleId") or it.get("styleCode") or "")) == n:
                return it, True
    want = _tokens(title, sku)
    for it in items:
        name = next((it[k] for k in RESALE_NAME_KEYS if isinstance(it.get(k), str)), "")
        if len(want & _tokens(name)) >= 3:
            return it, False
    return None, False

def to_resale(it, verified):
    s72 = _val(it, S72_KEYS)
    annual = _val(it, ANNUAL_KEYS)
    sales30 = round(s72 / 3 * 30) if s72 else (round(annual / 12) if annual else -1)   # -1 = this actor gives no sales counts
    return Resale(last_sale=_val(it, LAST_KEYS), avg_30d=_val(it, AVG_KEYS), sales_30d=sales30,
                  lowest_ask=_val(it, ASK_KEYS), verified=verified)

class ApifyProvider:
    def __init__(self, cfg, conn=None):
        self.cfg, self.conn = cfg, conn
        self.token = os.environ.get(cfg.get("api_key_env", "RESALE_API_KEY"), "")
        self.actor = cfg["actor"].replace("/", "~")
        self.ttl = cfg.get("cache_hours", 24) * 3600
        self.miss_ttl = cfg.get("miss_cache_hours", 72) * 3600
        self.budget = cfg.get("max_lookups_per_run", 60)
        self.daily_cap = cfg.get("max_lookups_per_day", 150)
        self.calls = 0
        self.errors = {}                     # what went wrong with StockX lookups this run, shown on the site
        self.day = time.strftime("%Y-%m-%d", time.gmtime())
        self.today = 0
        if conn:
            conn.execute("CREATE TABLE IF NOT EXISTS resale(key TEXT PRIMARY KEY, data TEXT, fetched REAL)")
            conn.execute("CREATE TABLE IF NOT EXISTS spend(day TEXT PRIMARY KEY, calls INTEGER)")
            row = conn.execute("SELECT calls FROM spend WHERE day=?", (self.day,)).fetchone()
            self.today = row[0] if row else 0

    def _cached(self, key):
        if not self.conn:
            return False, None
        row = self.conn.execute("SELECT data, fetched FROM resale WHERE key=?", (key,)).fetchone()
        if not row:
            return False, None
        data = json.loads(row[0])
        if time.time() - row[1] < (self.ttl if data else self.miss_ttl):
            return True, (Resale(**data) if data else None)
        return False, None

    def _store(self, key, res):
        if self.conn:
            from dataclasses import asdict
            self.conn.execute("INSERT OR REPLACE INTO resale VALUES(?,?,?)",
                              (key, json.dumps(asdict(res) if res else None), time.time()))
            self.conn.commit()

    def lookup(self, sku, title):
        key = norm(sku) or (title or "").lower()
        self.reason = ""
        hit, res = self._cached(key)
        if hit:
            self.reason = "cache"
            return res
        if self.calls >= self.budget or self.today >= self.daily_cap:
            self.reason = "budget"
            return None                      # over budget: skip for now, picked up on a later run
        self.calls += 1
        self.today += 1
        if self.conn:
            self.conn.execute("INSERT OR REPLACE INTO spend VALUES(?,?)", (self.day, self.today))
            self.conn.commit()
        try:
            r = requests.post(f"https://api.apify.com/v2/acts/{self.actor}/run-sync-get-dataset-items",
                              params={"token": self.token}, json=_fill(self.cfg["input"], sku if "-" in (sku or "") else title), timeout=300)
            if r.status_code not in (200, 201):
                print(f"  resale lookup failed ({r.status_code}) for {sku or title}: {r.text[:200]}")
                msg = f"HTTP {r.status_code}: {r.text[:140]}"
                self.errors[msg] = self.errors.get(msg, 0) + 1
                self.reason = "error"
                return None                  # failures are not cached, so they retry next run
            items = r.json()
        except Exception as e:
            print(f"  resale lookup error for {sku or title}: {e}")
            self.errors[str(e)[:140]] = self.errors.get(str(e)[:140], 0) + 1
            self.reason = "error"
            return None
        it, verified = pick(items if isinstance(items, list) else [], sku, title)
        res = to_resale(it, verified) if it else None
        self._store(key, res)
        return res


# ---- run -----------------------------------------------
SOURCES = {"shopify": scan_shopify, "feed": scan_feed, "scrape": scan_scrape}
PROVIDERS = {"csv": CsvProvider, "api": ApiProvider, "apify": ApifyProvider}

# ---- store list + discovery ----------------------------
SALE_PAGES = ["sale", "sales", "clearance", "outlet", "markdown", "last-chance", "final-sale", "all-sale"]
RECHECK_DAYS = 7      # a store that could not be read is probed again after this long

def load_list(path, defaults=None):
    """stores.txt: one 'Name | https://site.com' per line. # starts a comment. Duplicate websites are dropped."""
    p = pathlib.Path(path)
    out, hosts = [], set()
    if not p.exists():
        return out
    for line in p.read_text().splitlines():
        line = line.split("#")[0].strip()
        if "|" not in line:
            continue
        name, url = [x.strip() for x in line.split("|", 1)]
        u = urlparse(url)
        key = (u.netloc.lower().removeprefix("www."), u.path.rstrip("/"))
        if not name or not url.startswith("http") or key in hosts:
            continue
        hosts.add(key)
        out.append({"name": name, "type": "shopify", "base_url": url.rstrip("/"), "discover": True, **(defaults or {})})
    return out

def _has_products(data):
    return bool(data and data.get("products"))

def probe(store):
    """Work out how to read a store. Returns {'collection': 'sale'} / {'products_url': ...} or {} if unreadable."""
    base = store["base_url"].rstrip("/")
    if not _has_products(get_json(f"{base}/products.json?limit=1")):
        return {}                                       # not a Shopify shop, or it blocks us
    for c in SALE_PAGES:
        if _has_products(get_json(f"{base}/collections/{c}/products.json?limit=1")):
            return {"collection": c}
    return {"products_url": base + "/products.json?limit=250&page={page}"}   # no sale page: read everything, keep what is marked down

def discover(stores, conn):
    """Fill in how to read each listed store, remembering the answer so later scans skip the probing."""
    conn.execute("CREATE TABLE IF NOT EXISTS storetype(url TEXT PRIMARY KEY, info TEXT, checked REAL)")
    todo = []
    for s in stores:
        if not s.get("discover"):
            continue
        row = conn.execute("SELECT info, checked FROM storetype WHERE url=?", (s["base_url"],)).fetchone()
        info = json.loads(row[0]) if row else None
        fresh = row and (info or time.time() - row[1] < RECHECK_DAYS * 86400)
        if fresh:
            s.update(info or {"unreadable": True})
        else:
            todo.append(s)
    def work(s):
        try:
            return s, probe(s)
        except Exception:
            return s, {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for s, info in ex.map(work, todo):
            conn.execute("INSERT OR REPLACE INTO storetype VALUES(?,?,?)", (s["base_url"], json.dumps(info), time.time()))
            s.update(info or {"unreadable": True})
    conn.commit()

def scan_one(s):
    if s.get("unreadable"):
        return [], {"name": s["name"], "status": "unreadable", "items": 0, "on_sale": 0}
    try:
        found = SOURCES[s["type"]](s)
    except Exception as e:
        print(f"  {s['name']}: FAILED ({e})", file=sys.stderr)
        return [], {"name": s["name"], "status": "error", "items": 0, "on_sale": 0}
    on_sale = sum(1 for o in found if o.compare_at > o.price)
    return found, {"name": s["name"], "status": "ok" if found else "empty", "items": len(found), "on_sale": on_sale}

def scan_all(cfg):
    """Scan every store in parallel (each website still gets polite spacing). Returns (offers, per-store status)."""
    offers, status = [], []
    with ThreadPoolExecutor(max_workers=cfg.get("workers", 8)) as ex:
        for found, st in ex.map(scan_one, cfg["stores"]):
            offers += found
            status.append(st)
            print(f"  {st['name']}: {st['status']}" + (f", {st['items']} items, {st['on_sale']} on sale" if st["items"] else ""))
    ok = sum(1 for st in status if st["items"])
    print(f"Stores: {ok} readable of {len(status)} listed")
    return offers, status

SHOE_KIND = re.compile(r"shoe|sneaker|footwear|boot|sandal|slide|clog", re.I)
SHOE_WORDS = re.compile(r"\b(shoes?|sneakers?|dunk|jordan|air max|air force|air jordan|af1|yeezy|foam runner|slides?|sandals?|boots?|clogs?|"
                        r"runner|trainer|samba|gazelle|campus|superstar|stan smith|forum|ultraboost|nmd|retro|low|mid|high|"
                        r"cortez|pegasus|vomero|kayano|gel-|990|991|992|993|2002r|550|530|574|327|9060|clifton|bondi|cloud|chuck 70|old skool|sk8|slip-on|spizike|foamposite|kobe|lebron|kd \d|zoom)\b", re.I)
NOT_SHOE = re.compile(r"\b(tee|t-shirt|shirt|hoodie|crewneck|sweatshirt|sweatpants|jacket|vest|pants?|shorts?|jeans?|jersey|hat|cap|beanie|"
                      r"socks?|backpack|bag|duffel|tote|wallet|deck|wheels?|trucks?|bearings?|grip|helmet|gloves?|sunglasses|belt|"
                      r"laces?|insoles?|cleaner|keychain|poster|sticker|skateboard|board|towel|bottle|watch|sweater|fleece|dress)\b", re.I)
BRANDS = ("nike", "jordan", "adidas", "new balance", "asics", "yeezy", "puma", "reebok", "converse", "saucony", "hoka", "on ", "salomon", "vans")

def is_shoe(o):
    if SHOE_KIND.search(o.kind or ""):
        return True
    if o.kind and NOT_SHOE.search(o.kind):
        return False
    if NOT_SHOE.search(o.title) and not SHOE_WORDS.search(o.title):
        return False
    return bool(o.sku) or bool(SHOE_WORDS.search(o.title)) or bool(SHOE_KIND.search(o.title))

def lookup_priority(o):
    """Spend the limited StockX lookups on the most promising shoes first: sneaker brands, real discounts, real prices."""
    b = (o.brand + " " + o.title).lower()
    brand = 0 if any(x in b for x in BRANDS) else 1
    return (brand, -min(o.discount_pct, 70) * min(o.price, 250))

NOISE = re.compile(r"\b(mens?|womens?|kids?|boys?|girls?|lifestyle|running|basketball|casual|shoes?|sneakers?|footwear)\b", re.I)

def search_title(o):
    """A StockX-friendly name for shoes with no style code: brand + model + colorway, minus store filler words."""
    t = NOISE.sub(" ", re.sub(r"[()/]", " ", o.title))
    t = re.sub(r"\s+", " ", t).strip()
    b = o.brand or ""
    return t if (not b or b.lower() in t.lower()) else f"{b} {t}"

def checkout(o, store):
    """Best single coupon (codes don't stack) plus shipping. Returns (price after coupon, shipping, code, auto_detected)."""
    best, code, auto = o.price, "", False
    for c in store.get("coupons", []):
        if o.price < c.get("min_spend", 0):
            continue
        after = o.price - c.get("amount", 0) - o.price * c.get("pct", 0) / 100
        if after < best:
            best, code, auto = max(after, 0), c["code"], bool(c.get("auto"))
    ship = 0.0 if best >= store.get("free_shipping_over", 1e9) else store.get("shipping", 0.0)
    return round(best, 2), ship, code, auto

LAST = {}

def evaluate(cfg, offers, provider):
    f, rel = cfg["filters"], {s["name"]: s.get("reliability", 6) for s in cfg["stores"]}
    by_name = {s["name"]: s for s in cfg["stores"]}
    out = []
    n = dict(total=len(offers), not_shoes=0, discounted=0, in_price_range=0, has_style_code=0, priced=0,
             waiting_for_budget=0, no_stockx_match=0, too_few_sales=0, not_profitable=0)
    for o in sorted(offers, key=lookup_priority):   # best prospects first, so capped lookups go to the best
        if not is_shoe(o):
            n["not_shoes"] += 1
            continue
        eff, ship, code, auto = checkout(o, by_name[o.store])
        was = o.compare_at if o.compare_at > o.price else 0
        disc = round((1 - eff / was) * 100) if was else 0
        if disc < f["min_discount"]:
            continue
        n["discounted"] += 1
        if not (f["min_price"] <= eff <= f["max_price"]):
            continue
        n["in_price_range"] += 1
        if f["require_sku"] and not o.sku:
            continue
        n["has_style_code"] += 1
        res = provider.lookup(o.sku, search_title(o))
        if not res or res.value <= 0:
            n["waiting_for_budget" if getattr(provider, "reason", "") == "budget" else "no_stockx_match"] += 1
            continue
        n["priced"] += 1
        if 0 <= res.sales_30d < f["min_sales_30d"]:
            n["too_few_sales"] += 1
            continue
        p, roi = profit(eff, res.value, cfg["costs"], ship)
        if p < f["min_profit"] or roi < f["min_roi"]:
            n["not_profitable"] += 1
            continue
        d = to_dict(o)
        d.update(stockx_url="https://stockx.com/search?s=" + quote(o.sku or o.title),
                 price_after_coupon=eff, coupon=code, coupon_auto=auto, shipping=ship,
                 discount=disc, resale=round(res.value, 2), last_sale=round(res.last_sale, 2), lowest_ask=round(res.lowest_ask, 2), sales_30d=res.sales_30d, resale_verified=res.verified,
                 profit=p, roi=roi, score=score(roi, res.sales_30d, disc, rel.get(o.store, 6)))
        out.append(d)
    LAST["funnel"] = dict(n, profitable=0)
    print("Funnel: " + " | ".join(f"{k.replace('_', ' ')} {v}" for k, v in n.items()) + f" | profitable {len(out)}")
    LAST["funnel"]["profitable"] = len(out)
    return sorted(out, key=lambda d: d["score"], reverse=True)

def main(path="config.yaml"):
    cfg = yaml.safe_load(open(path))
    conn = connect(cfg.get("db_path", "deals.sqlite"))
    if cfg.get("store_list"):
        named = {s["name"] for s in cfg.get("stores", [])}
        cfg["stores"] = cfg.get("stores", []) + [s for s in load_list(cfg["store_list"], cfg.get("store_defaults"))
                                                 if s["name"] not in named]
    print(f"Finding out how to read {len(cfg['stores'])} stores...")
    discover(cfg["stores"], conn)
    print("Scanning stores...")
    offers, status = scan_all(cfg)
    add_auto_coupons(cfg)
    provider = PROVIDERS[cfg["resale"]["type"]](cfg["resale"], conn)
    deals = evaluate(cfg, offers, provider)
    fresh = [d for d in deals if is_new_or_dropped(conn, d["url"], d["price"])]
    if fresh and push(cfg.get("alerts", {}), fresh):
        for d in fresh:
            mark_alerted(conn, d["url"], d["price"])
    conn.commit()
    out = pathlib.Path(cfg.get("output", "site/deals.json"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"updated": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "scanned": len(offers), "stores": status, "funnel": LAST.get("funnel", {}),
                                 "lookup_errors": getattr(provider, "errors", {}), "deals": deals}, indent=1))
    print(f"{len(offers)} scanned, {len(deals)} profitable, {len(fresh)} new alerts -> {out}")

if __name__ == "__main__":
    main(*sys.argv[1:])
