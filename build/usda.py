#!/usr/bin/env python3
"""
USDA FoodData Central, Branded Foods (public domain, CC0 1.0) -> rows of the Tellidar mirror.

Optional source "usda" of build_mirror.py. Only barcodes that no Open Food Facts family database
has get a row (OFF wins), so the app's lookup order is: OFF family -> USDA -> live OFF API.

Facts this relies on (checked 2026-12-06):
  * Download page https://fdc.nal.usda.gov/download-datasets lists the Branded Foods CSV as
    https://fdc.nal.usda.gov/fdc-datasets/FoodData_Central_branded_food_csv_<YYYY-MM-DD>.zip
    (Oct 2026 release: 2026-10-29, "432M zipped / 3G unzipped"). New releases come about every
    six months (April / October).
  * Data dictionary (https://fdc.nal.usda.gov/portal-data/external/dataDictionary):
      - food_nutrient.amount = "Amount of the nutrient per 100g of food. Specified in unit defined
        in the nutrient"; nutrient.unit_name = "The standard unit of measure for the nutrient
        (per 100g of food)".
      - branded_food.gtin_upc: "Duplicate codes signify an update to the GTIN/UPC product" -
        "use the publication_date found in the food table to distinguish when each update was
        published".
  * Branded Foods documentation (https://fdc.nal.usda.gov/GBFPD_Documentation): "USDA standardizes
    the reported values by calculating nutrient values per 100 grams from those values provided
    per serving"; "Data are converted to a 100-unit basis, either gram (g) or milliliter (ml)".
  * Licence (https://fdc.nal.usda.gov/api-guide): "USDA FoodData Central data are in the public
    domain and they are not copyrighted. They are published under CC0 1.0 Universal (CC0 1.0)."
    "No permission is needed for their use, but we request that users list FoodData Central as the
    source of the data".
  * Nutrient ids (FDC API, Cheerios 2517161): 1008 Energy (208, KCAL), 1003 Protein (203, G),
    1004 Total lipid (fat) (204, G), 1005 Carbohydrate, by difference (205, G), 2000 Total Sugars
    (269, G), 1079 Fiber, total dietary (291, G), 1093 Sodium, Na (307, MG), 1258 Fatty acids,
    total saturated (606, G). nutrient.csv is read when present; these ids are the fallback.

Memory stays flat: the 3 GB of CSV is streamed out of the zip; the "newest version per GTIN"
choice and the nutrient join go through a temporary SQLite file next to the output.

CLI (used by the workflow, so the 430 MB zip is downloaded only when USDA publishes a new one):
    python build/usda.py resolve [--previous-manifest prev/manifest.json]   # prints url=... file=...
    python build/usda.py download --url <url> --dest usda-cache            # streamed, verified
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
import zipfile
from typing import Any, Iterator

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mirror_common as mc  # noqa: E402

SOURCE = "usda"
NAME = "USDA FoodData Central (Branded Foods)"
SITE = "https://fdc.nal.usda.gov"
DOWNLOAD_PAGE = "https://fdc.nal.usda.gov/download-datasets"
FILE_RE = re.compile(r"FoodData_Central_branded_food_csv_(\d{4}-\d{2}-\d{2})\.zip")
URL_PREFIX = "https://fdc.nal.usda.gov/fdc-datasets/"
ATTRIBUTION = ("Contains data from USDA FoodData Central (Branded Foods), U.S. Department of Agriculture, "
               "Agricultural Research Service, fdc.nal.usda.gov, public domain (CC0 1.0).")
# The row's licence differs from the OFF family rows; kept in the payload so the app can say so.
PAYLOAD_KEY = "usda"

# nutrient_nbr -> (app key, expected unit). The app (Product::nutriment) reads "<key>_100g".
NBR_MAP = {
    "208": ("energy-kcal", "KCAL"),
    "268": ("energy-kj", "KJ"),
    "203": ("proteins", "G"),
    "204": ("fat", "G"),
    "298": ("fat", "G"),            # "Total fat (NLEA)": only used when 204 is absent
    "205": ("carbohydrates", "G"),
    "269": ("sugars", "G"),
    "269.3": ("sugars", "G"),       # "Sugars, Total": only used when 269 is absent
    "291": ("fiber", "G"),
    "606": ("saturated-fat", "G"),
    "307": ("sodium", "MG"),
}
SECONDARY_NBR = {"298", "269.3"}
FALLBACK_IDS = {1008: "208", 1062: "268", 1003: "203", 1004: "204", 1005: "205", 2000: "269", 1063: "269.3",
                1079: "291", 1258: "606", 1093: "307"}
UNIT_FACTOR_TO_G = {"G": 1.0, "MG": 0.001, "UG": 0.000001}

# Score-relevant categories only (METHODOLOGY §1.5: water, beverages, fats, cheese, out of scope).
# USDA's branded_food_category is free text from GDSN/Label Insight; matched on words, never guessed
# beyond these groups (everything else stays without a category, i.e. "general food").
_CAT_RULES: list[tuple[re.Pattern, list[str]]] = [
    (re.compile(r"\b(baby|infant|toddler)\b", re.I), ["en:baby-foods"]),
    (re.compile(r"\b(alcohol|alcoholic|beer|wine|spirits|liquor|liqueur|cocktail mixers with alcohol)\b", re.I), ["en:alcoholic-beverages"]),
    (re.compile(r"\bcheese\b", re.I), ["en:cheeses"]),
    (re.compile(r"\b(cooking oils?|vegetable (and|&) cooking oils|oils?)\b", re.I), ["en:fats", "en:vegetable-oils"]),
    (re.compile(r"\b(nut (and|&) seed butters?|peanut butter)\b", re.I), ["en:fats", "en:nut-butters"]),
    (re.compile(r"\b(butter (and|&) spreads?|margarine)\b", re.I), ["en:fats"]),
]
_BEV_RE = re.compile(r"\b(soda|sodas|soft drinks?|juices?|nectars?|drinks?|beverages?|smoothies?|iced (and|&) bottle(d)? tea|"
                     r"bottled tea|milk substitutes?|plant based milk|water|waters|milk)\b", re.I)
_NOT_BEV_RE = re.compile(r"\b(powder(ed)?|mix(es)?|bags?|ground|whole bean|additives?|enhancers?|concentrates?|"
                         r"condensed|evaporated|cream|creamer|dry|instant|syrups?|soups?)\b", re.I)
_PLAIN_WATER_RE = re.compile(r"^\s*(purified|natural|spring|mineral|artesian|natural spring|distilled|alkaline)?\s*water\.?\s*$", re.I)


# --------------------------------------------------------------------------- small helpers

def log(msg: str) -> None:
    mc.log("[usda] " + msg)


def gtin_check_ok(code: str) -> bool:
    """GS1 mod-10 check digit (same as the app's Text::gtinValid for 8/12/13/14 digits)."""
    if not re.fullmatch(r"\d{8}|\d{12,14}", code):
        return False
    digits = [int(c) for c in code]
    check = digits.pop()
    total, w = 0, 3
    for d in reversed(digits):
        total += d * w
        w = 1 if w == 3 else 3
    return (10 - total % 10) % 10 == check


def normalize_gtin(raw: Any) -> str | None:
    """USDA gtin_upc -> the barcode form the mirror stores.

    USDA mixes 12-digit UPC-A, 13-digit EAN and 14-digit zero-padded GTINs. Leading zeros never
    change a GTIN's check digit, so: strip them, then pad to 13 digits (UPC-A becomes "0" + UPC,
    exactly what the app's twin rule maps a 12-digit scan to). An 8-digit value stays EAN-8; a
    14-digit GTIN with a non-zero indicator digit stays 14 digits. The check digit must be valid.
    """
    s = re.sub(r"\D", "", str(raw or ""))
    if len(s) < 8 or len(s) > 14:
        return None
    if len(s) == 8:
        code = s
    else:
        t = s.lstrip("0")
        if not t:
            return None
        code = t.zfill(13) if len(t) <= 13 else t
    return code if gtin_check_ok(code) else None


def twins(code: str) -> list[str]:
    """Same twin rule as the app (ProductRepository::lookup / MirrorSource::fetch), plus the 14-digit form."""
    out = [code]
    if len(code) == 12:
        out.append("0" + code)
    elif len(code) == 13:
        if code[0] == "0":
            out.append(code[1:])
        out.append("0" + code)
    return out


def _date_t(s: str | None) -> int | None:
    s = (s or "").strip()[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return None
    try:
        return int(dt.datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp())
    except ValueError:
        return None


def _num(s: Any) -> float | None:
    return mc._num(s)


_WORD_RE = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)?")


def display_case(s: str | None) -> str | None:
    """'CHEERIOS CEREAL' -> 'Cheerios Cereal' (only for text without any lower-case letter)."""
    s = mc._str(s)
    if s is None:
        return None
    s = re.sub(r"\s+", " ", s)
    if re.search(r"[a-z]", s) or len(re.findall(r"[A-Z]", s)) < 3:
        return s
    return _WORD_RE.sub(lambda m: m.group(0)[0].upper() + m.group(0)[1:].lower(), s)


def country_tag(country: str | None) -> str | None:
    c = mc._str(country)
    if c is None:
        return None
    slug = re.sub(r"[^a-z0-9]+", "-", c.lower()).strip("-")
    return "en:" + slug if slug else None


def category_tags(cat: str | None, ingredients: str | None) -> list[str]:
    """USDA branded_food_category -> the few OFF category tags that change how the score is computed."""
    c = mc._str(cat) or ""
    if not c:
        return []
    for rx, tags in _CAT_RULES:
        if rx.search(c):
            return list(tags)
    if c.strip().lower() == "milk":
        return ["en:beverages", "en:milks"]
    if _BEV_RE.search(c) and not _NOT_BEV_RE.search(c):
        if re.search(r"\bwaters?\b", c, re.I) and _PLAIN_WATER_RE.match(ingredients or ""):
            return ["en:beverages", "en:waters"]
        # Never "en:waters" otherwise: a flavoured or sweetened water must not get water's grade.
        return ["en:beverages"]
    return []


def _serving_unit(u: str | None) -> str | None:
    u = (u or "").strip().lower()
    if u in ("g", "grm", "gm", "gram", "grams"):
        return "g"
    if u in ("ml", "mlt", "milliliter", "millilitre", "milliliters"):
        return "ml"
    return None


# --------------------------------------------------------------------------- input: zip or folder

class UsdaInput:
    """The CSV files of one Branded Foods release, from the official zip or from a folder.

    Members are streamed (never extracted to disk). Python's zipfile cannot read Deflate64, which
    some Windows-made zips over 2 GB use: then `unzip -p` (Info-ZIP, on the GitHub runner) streams it.
    """

    def __init__(self, path: str):
        self.path = path
        self.is_dir = os.path.isdir(path)
        self.members: dict[str, str] = {}
        if self.is_dir:
            for root, _dirs, files in os.walk(path):
                for f in files:
                    if f.lower().endswith(".csv"):
                        self.members.setdefault(f.lower(), os.path.join(root, f))
        else:
            with zipfile.ZipFile(path) as z:
                for info in z.infolist():
                    base = os.path.basename(info.filename).lower()
                    if base.endswith(".csv"):
                        self.members.setdefault(base, info.filename)

    def has(self, name: str) -> bool:
        return name in self.members

    def rows(self, name: str) -> Iterator[dict[str, str]]:
        if name not in self.members:
            raise IOError(f"{self.path}: {name} not found (members: {sorted(self.members)})")
        csv.field_size_limit(1 << 26)
        if self.is_dir:
            with open(self.members[name], encoding="utf-8-sig", errors="replace", newline="") as f:
                yield from csv.DictReader(f)
            return
        z = zipfile.ZipFile(self.path)
        info = z.getinfo(self.members[name])
        proc = None
        try:
            if info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA):
                raw = z.open(info)
            else:
                if not shutil.which("unzip"):
                    raise IOError(f"{name}: compression method {info.compress_type} needs the 'unzip' tool")
                proc = subprocess.Popen(["unzip", "-p", self.path, self.members[name]], stdout=subprocess.PIPE)
                raw = proc.stdout
            text = io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace", newline="")
            yield from csv.DictReader(text)
        finally:
            if proc is not None:
                proc.stdout.close()
                if proc.wait() != 0:
                    raise IOError(f"unzip failed for {name}")
            z.close()


# --------------------------------------------------------------------------- download

def discover_latest(html: str) -> tuple[str, str] | None:
    """(url, date) of the newest Branded Foods CSV zip linked from the download page."""
    found = {m.group(1): m.group(0) for m in FILE_RE.finditer(html)}
    if not found:
        return None
    date = max(found)
    return URL_PREFIX + found[date], date


def resolve(previous_manifest: str | None = None, page_url: str = DOWNLOAD_PAGE) -> tuple[str, str]:
    """Latest release URL from the download page; the previous build's URL if the page cannot be read."""
    try:
        req = urllib.request.Request(page_url, headers={"User-Agent": mc.USER_AGENT})
        with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310 - fixed https URL
            hit = discover_latest(r.read().decode("utf-8", "replace"))
        if hit:
            return hit[0], os.path.basename(hit[0])
        log("download page has no Branded Foods CSV link (layout changed?)")
    except OSError as e:
        log(f"cannot read {page_url}: {e}")
    if previous_manifest and os.path.exists(previous_manifest):
        with open(previous_manifest, encoding="utf-8") as f:
            prev = json.load(f)
        prev = prev.get("manifest", prev)
        url = ((prev.get("sources") or {}).get(SOURCE) or {}).get("release_url")
        if url and FILE_RE.search(url):
            log(f"using the previous build's release {url}")
            return url, os.path.basename(url)
    raise SystemExit("USDA: no Branded Foods release URL found")


def download(url: str, dest_dir: str, retries: int = 3) -> str:
    """Stream the zip to dest_dir/<file name> (never held in memory). Size and zip integrity checked."""
    if not (url.startswith(URL_PREFIX) and FILE_RE.search(url)):
        raise SystemExit(f"refusing unexpected USDA URL {url}")
    os.makedirs(dest_dir, exist_ok=True)
    path = os.path.join(dest_dir, os.path.basename(url))
    if os.path.exists(path) and zipfile.is_zipfile(path):
        log(f"{path} already present (cache)")
        return path
    for attempt in range(1, retries + 1):
        tmp = path + ".part"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": mc.USER_AGENT})
            with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:  # noqa: S310
                expected = r.headers.get("Content-Length")
                n = 0
                while True:
                    b = r.read(8 << 20)
                    if not b:
                        break
                    f.write(b)
                    n += len(b)
            if expected and expected.isdigit() and int(expected) != n:
                raise IOError(f"got {n} bytes, expected {expected}")
            with zipfile.ZipFile(tmp) as z:  # central directory readable = not truncated
                names = [os.path.basename(i.filename).lower() for i in z.infolist()]
            if "branded_food.csv" not in names or "food_nutrient.csv" not in names:
                raise IOError(f"unexpected zip content {names}")
            os.replace(tmp, path)
            log(f"downloaded {url}: {n / 1e6:.0f} MB")
            return path
        except (OSError, zipfile.BadZipFile) as e:
            log(f"download attempt {attempt} failed: {e}")
            if os.path.exists(tmp):
                os.remove(tmp)
            time.sleep(10 * attempt)
    raise SystemExit(f"USDA download failed: {url}")


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(8 << 20), b""):
            h.update(b)
    return h.hexdigest()


# --------------------------------------------------------------------------- load

def _nutrient_ids(inp: UsdaInput) -> dict[int, tuple[str, str, float]]:
    """nutrient.id -> (app key, nbr, factor to the app's unit) for the nutrients the app reads."""
    out: dict[int, tuple[str, str, float]] = {}
    if inp.has("nutrient.csv"):
        for r in inp.rows("nutrient.csv"):
            nbr = (r.get("nutrient_nbr") or "").strip()
            if nbr.endswith(".0"):
                nbr = nbr[:-2]
            unit = (r.get("unit_name") or "").strip().upper()
            try:
                nid = int(r.get("id") or "")
            except ValueError:
                continue
            if nbr not in NBR_MAP:
                continue
            key, want = NBR_MAP[nbr]
            if key.startswith("energy"):
                if unit != want:
                    continue  # never mix kcal and kJ
                factor = 1.0
            else:
                if unit not in UNIT_FACTOR_TO_G:
                    continue
                factor = UNIT_FACTOR_TO_G[unit]  # the app stores grams (sodium too)
            out[nid] = (key, nbr, factor)
    if not out:
        for nid, nbr in FALLBACK_IDS.items():
            key, want = NBR_MAP[nbr]
            out[nid] = (key, nbr, 1.0 if key.startswith("energy") else UNIT_FACTOR_TO_G[want])
    return out


def build_payload(b: dict, nutr: dict[str, float]) -> tuple[dict, dict]:
    """(payload, extra) for one chosen USDA version. payload uses the API v2 field names the app reads."""
    desc = display_case(b.get("description")) or display_case(b.get("short_description"))
    brand = display_case(b.get("brand_name")) or display_case(b.get("brand_owner"))
    owner = display_case(b.get("brand_owner"))
    ingredients = mc._str(b.get("ingredients"))
    raw: dict[str, Any] = {"code": b["gtin"], "product_type": "food", "lang": "en"}
    if desc:
        raw["product_name"] = desc[:1000]
    if brand:
        raw["brands"] = brand[:1000]
    if ingredients:
        raw["ingredients_text"] = ingredients[: mc.MAX_LEN["ingredients_text"]]
    q = _num(b.get("serving_size"))
    unit = _serving_unit(b.get("serving_size_unit"))
    household = mc._str(b.get("household_serving_fulltext"))
    if q is not None and q > 0 and unit:
        qs = f"{q:g} {unit}"
        raw["serving_size"] = (f"{household} ({qs})" if household else qs)[:1000]
        raw["serving_quantity"] = int(q) if float(q).is_integer() else q
        raw["serving_quantity_unit"] = unit
    elif household:
        raw["serving_size"] = household[:1000]
    pkg = mc._str(b.get("package_weight"))
    if pkg:
        raw["quantity"] = pkg[:1000]
    cats = category_tags(b.get("branded_food_category"), ingredients)
    if cats:
        raw["categories_tags"] = cats
    ct = country_tag(b.get("market_country"))
    if ct:
        raw["countries_tags"] = [ct]
    lm = _date_t(b.get("modified_date")) or _date_t(b.get("available_date")) or _date_t(b.get("publication_date"))
    if lm:
        raw["last_modified_t"] = lm
    if nutr:
        raw["nutrition_data_per"] = "100g"  # USDA: per 100 g, or per 100 ml for liquids
        raw["nutriments"] = nutr
    meta = {k: v for k, v in {
        "fdc_id": int(b["fdc_id"]),
        "category": mc._str(b.get("branded_food_category")),
        "brand_owner": owner,
        "market_country": mc._str(b.get("market_country")),
        "data_source": mc._str(b.get("data_source")),
        "modified": mc._str(b.get("modified_date")),
        "available": mc._str(b.get("available_date")),
        "published": mc._str(b.get("publication_date")),
        "discontinued": mc._str(b.get("discontinued_date")),
    }.items() if v not in (None, "")}
    raw[PAYLOAD_KEY] = meta
    return raw, {"brand_owner": owner}


def load(con: sqlite3.Connection, spec: str, fetched_at: int, work_dir: str, payload_encoding: str = "zlib",
         batch_size: int = 5000, release_url: str | None = None) -> dict:
    """Add USDA rows to an open mirror database that already holds the OFF family rows.

    Only barcodes (and their UPC-A/EAN-13 twins) absent from off_products are added, so the OFF
    family always wins. Rows have off_last_modified NULL: a later OFF delta patch for the same
    barcode replaces them (the patch upsert overwrites rows without a last-modified time).
    """
    t0 = time.time()
    inp = UsdaInput(spec)
    stats: dict[str, Any] = {"name": NAME, "url": spec, "release_url": release_url, "licence": "CC0-1.0",
                             "attribution": ATTRIBUTION, "branded_rows": 0, "bad_gtin": 0, "gtins": 0,
                             "superseded_versions": 0, "discontinued": 0, "in_off_family": 0, "empty": 0, "kept": 0,
                             "nutrient_rows": 0, "nutrient_conflicts": 0, "nutrient_implausible": 0,
                             "with_ingredients": 0, "with_nutrition": 0, "max_last_modified": 0}
    if os.path.isfile(spec):
        stats["export_bytes"] = os.path.getsize(spec)
        stats["export_sha256"] = sha256_file(spec)
        m = FILE_RE.search(os.path.basename(spec))
        stats["release_date"] = m.group(1) if m else None
    os.makedirs(work_dir, exist_ok=True)
    stage_path = os.path.join(work_dir, "usda-stage.sqlite")
    if os.path.exists(stage_path):
        os.remove(stage_path)
    st = sqlite3.connect(stage_path)
    st.executescript("""
        PRAGMA journal_mode = OFF; PRAGMA synchronous = OFF; PRAGMA cache_size = -131072;
        CREATE TABLE food (fdc_id INTEGER PRIMARY KEY, description TEXT, pub TEXT);
        CREATE TABLE ver (fdc_id INTEGER PRIMARY KEY, gtin TEXT NOT NULL, pub TEXT, modified TEXT, available TEXT);
        CREATE TABLE chosen (fdc_id INTEGER PRIMARY KEY, gtin TEXT NOT NULL, row TEXT);
        CREATE TABLE nut (fdc_id INTEGER NOT NULL, key TEXT NOT NULL, nbr TEXT NOT NULL, value REAL NOT NULL);
    """)

    # 1. food.csv: description and publication date of every branded food version.
    buf = []
    for r in inp.rows("food.csv"):
        dtype = (r.get("data_type") or "branded_food").strip()
        if dtype and dtype != "branded_food":
            continue
        try:
            fid = int(r.get("fdc_id") or "")
        except ValueError:
            continue
        buf.append((fid, r.get("description"), (r.get("publication_date") or "")[:10]))
        if len(buf) >= 50000:
            st.executemany("INSERT OR REPLACE INTO food VALUES (?, ?, ?)", buf)
            buf.clear()
    st.executemany("INSERT OR REPLACE INTO food VALUES (?, ?, ?)", buf)
    st.commit()

    # 2. branded_food.csv, pass 1: versions per GTIN (no text kept).
    buf = []
    for r in inp.rows("branded_food.csv"):
        stats["branded_rows"] += 1
        code = normalize_gtin(r.get("gtin_upc"))
        try:
            fid = int(r.get("fdc_id") or "")
        except ValueError:
            code = None
        if code is None:
            stats["bad_gtin"] += 1
            continue
        buf.append((fid, code, None, (r.get("modified_date") or "")[:10], (r.get("available_date") or "")[:10]))
        if len(buf) >= 50000:
            st.executemany("INSERT OR REPLACE INTO ver VALUES (?, ?, ?, ?, ?)", buf)
            buf.clear()
    st.executemany("INSERT OR REPLACE INTO ver VALUES (?, ?, ?, ?, ?)", buf)
    st.execute("UPDATE ver SET pub = (SELECT pub FROM food WHERE food.fdc_id = ver.fdc_id)")
    st.execute("CREATE INDEX ver_gtin ON ver (gtin, pub, modified, available, fdc_id)")
    st.commit()

    # Newest version per GTIN: latest publication_date (data dictionary), then modified, available, fdc_id.
    newest: dict[int, str] = {}
    last = None
    for fid, code in st.execute("SELECT fdc_id, gtin FROM ver ORDER BY gtin, pub DESC, modified DESC, available DESC, fdc_id DESC"):
        if code == last:
            stats["superseded_versions"] += 1
            continue
        last = code
        newest[fid] = code
    stats["gtins"] = len(newest)

    # 3. branded_food.csv, pass 2: full fields of the chosen versions only.
    buf = []
    for r in inp.rows("branded_food.csv"):
        try:
            fid = int(r.get("fdc_id") or "")
        except ValueError:
            continue
        code = newest.get(fid)
        if code is None:
            continue
        keep = {k: (v.strip() if isinstance(v, str) else v) for k, v in r.items()
                if k in ("brand_owner", "brand_name", "subbrand_name", "ingredients", "serving_size", "serving_size_unit",
                         "household_serving_fulltext", "branded_food_category", "data_source", "package_weight",
                         "modified_date", "available_date", "discontinued_date", "market_country", "short_description")}
        buf.append((fid, code, mc.json_dumps(keep)))
        if len(buf) >= 20000:
            st.executemany("INSERT OR REPLACE INTO chosen VALUES (?, ?, ?)", buf)
            buf.clear()
    st.executemany("INSERT OR REPLACE INTO chosen VALUES (?, ?, ?)", buf)
    st.commit()

    # 4. food_nutrient.csv: the app's nutrients for the chosen versions (amounts are per 100 g/ml).
    ids = _nutrient_ids(inp)
    buf = []
    for r in inp.rows("food_nutrient.csv"):
        try:
            nid = int(r.get("nutrient_id") or "")
        except ValueError:
            continue
        m = ids.get(nid)
        if m is None:
            continue
        try:
            fid = int(r.get("fdc_id") or "")
        except ValueError:
            continue
        if fid not in newest:
            continue
        v = _num(r.get("amount"))
        if v is None:
            continue
        buf.append((fid, m[0], m[1], v * m[2]))
        stats["nutrient_rows"] += 1
        if len(buf) >= 100000:
            st.executemany("INSERT INTO nut VALUES (?, ?, ?, ?)", buf)
            buf.clear()
    st.executemany("INSERT INTO nut VALUES (?, ?, ?, ?)", buf)
    st.execute("CREATE INDEX nut_fdc ON nut (fdc_id)")
    st.commit()

    # 5. Rows: OFF family wins; one row per GTIN.
    cur = con.cursor()
    exists = con.cursor()
    out_batch: list[tuple] = []
    q = ("SELECT c.fdc_id, c.gtin, c.row, f.description, f.pub FROM chosen c LEFT JOIN food f ON f.fdc_id = c.fdc_id "
         "ORDER BY c.fdc_id")
    nut_q = st.cursor()
    for fid, code, row_json, desc, pub in st.execute(q):
        tw = twins(code)
        hit = exists.execute("SELECT 1 FROM off_products WHERE barcode IN (%s) LIMIT 1" % ",".join("?" * len(tw)), tw).fetchone()
        if hit:
            stats["in_off_family"] += 1
            continue
        b = json.loads(row_json)
        b.update(fdc_id=fid, gtin=code, description=desc, publication_date=pub)
        nutr = _nutrients(nut_q.execute("SELECT key, nbr, value FROM nut WHERE fdc_id = ?", (fid,)).fetchall(), stats)
        raw, extra = build_payload(b, nutr)
        has_name = bool(raw.get("product_name"))
        has_ingr = bool(raw.get("ingredients_text"))
        has_nutr = mc.has_nutrition(nutr)
        if not (has_name and (has_ingr or has_nutr)):
            stats["empty"] += 1  # a bare name is not worth a row (the app would show no score anyway)
            continue
        if b.get("discontinued_date"):
            stats["discontinued"] += 1
        stats["kept"] += 1
        stats["with_ingredients"] += 1 if has_ingr else 0
        stats["with_nutrition"] += 1 if has_nutr else 0
        lm = raw.get("last_modified_t") or 0
        stats["max_last_modified"] = max(stats["max_last_modified"], lm)
        cats = raw.get("categories_tags") or []
        row = {
            "barcode": code, "source": SOURCE, "status": "found",
            "product_name": mc._cut(raw.get("product_name"), 255), "product_name_ar": None, "product_name_en": None,
            "brands": mc._cut(raw.get("brands"), 255), "main_category": cats[-1] if cats else None, "image_url": None,
            "has_ingredients": 1 if has_ingr else 0, "has_nutrition": 1 if has_nutr else 0, "has_image": 0,
            # NULL on purpose: an OFF row for this barcode (daily patch) always replaces it.
            "off_last_modified": None,
            "payload": mc.encode_payload(mc.json_dumps(raw), payload_encoding),
            "fetched_at": int(fetched_at),
            "fts_names": mc.index_text(raw.get("product_name")),
            "fts_brands": mc.index_text(raw.get("brands"), extra.get("brand_owner")),
        }
        out_batch.append(tuple(row[c] for c in mc.ROW_COLUMNS))
        if len(out_batch) >= batch_size:
            cur.executemany(INSERT_SQL, out_batch)
            out_batch.clear()
    if out_batch:
        cur.executemany(INSERT_SQL, out_batch)
    con.commit()
    st.close()
    os.remove(stage_path)
    stats["seconds"] = round(time.time() - t0, 1)
    log(f"done: {stats['branded_rows']:,} versions, {stats['gtins']:,} GTINs, {stats['in_off_family']:,} already in the "
        f"OFF family, {stats['kept']:,} rows added ({stats['seconds']} s)")
    return stats


# A USDA row never replaces anything already in the mirror.
INSERT_SQL = "INSERT OR IGNORE INTO off_products (" + ", ".join(mc.ROW_COLUMNS) + ") VALUES (" + ", ".join("?" * len(mc.ROW_COLUMNS)) + ")"


def _nutrients(rows: list[tuple[str, str, float]], stats: dict) -> dict[str, float]:
    """Rows (key, nbr, value) of one food -> {"<key>_100g": value}. Conflicting duplicates are dropped."""
    by_key: dict[str, dict[str, list[float]]] = {}
    for key, nbr, v in rows:
        by_key.setdefault(key, {}).setdefault(nbr, []).append(v)
    out: dict[str, float] = {}
    for key, per_nbr in by_key.items():
        primary = [n for n in per_nbr if n not in SECONDARY_NBR]
        vals = per_nbr[primary[0]] if primary else next(iter(per_nbr.values()))
        lo, hi = min(vals), max(vals)
        if hi - lo > max(0.01 * abs(hi), 1e-9):
            stats["nutrient_conflicts"] += 1
            continue  # two different amounts for one nutrient: we cannot tell which is right
        v = vals[0]
        limit = 1000.0 if key == "energy-kcal" else 4200.0 if key == "energy-kj" else 100.0
        if v < 0 or v > limit:
            stats["nutrient_implausible"] += 1  # impossible per 100 g/ml
            continue
        v = round(v, 6)
        out[key + "_100g"] = int(v) if v.is_integer() else v
    if "sodium_100g" in out:
        out["salt_100g"] = round(out["sodium_100g"] * 2.5, 6)  # METHODOLOGY §1.2 (same factor as the app)
    if "carbohydrates_100g" in out and "fiber_100g" in out:
        # US "Total Carbohydrate" includes dietary fiber (FDA: total carbohydrate = total sugars + dietary
        # fiber + sugar alcohols + ..., https://www.accessdata.fda.gov/scripts/InteractiveNutritionFactsLabel/total-carbohydrate.cfm;
        # USDA's value is "Carbohydrate, by difference"). The app follows the EU/Open Food Facts convention,
        # where carbohydrate excludes fibre (it adds fibre separately in its energy and consistency checks).
        c = round(max(0.0, out["carbohydrates_100g"] - out["fiber_100g"]), 6)
        out["carbohydrates_100g"] = int(c) if c.is_integer() else c
    return out


# --------------------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("resolve", help="print url=... and file=... of the latest Branded Foods CSV release")
    r.add_argument("--previous-manifest")
    r.add_argument("--page", default=DOWNLOAD_PAGE)
    d = sub.add_parser("download", help="stream one release zip into a folder (no-op when already there)")
    d.add_argument("--url", required=True)
    d.add_argument("--dest", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "resolve":
        url, name = resolve(args.previous_manifest, args.page)
        print(f"url={url}")
        print(f"file={name}")
        return 0
    print(download(args.url, args.dest))
    return 0


if __name__ == "__main__":
    sys.exit(main())
