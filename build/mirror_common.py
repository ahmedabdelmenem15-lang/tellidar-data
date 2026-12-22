"""
Shared code for the Tellidar Open Food Facts mirror (build_mirror.py and delta.py).

What lives here:
  * SOURCES            - the four Open Food Facts family databases and their export URLs
  * normalize_product  - one raw OFF/OBF/OPF/OPFF product document -> one mirror row
  * normalize_text     - the Arabic/Latin search normaliser (mirrored 1:1 in PHP, see
                         integration/MirrorSource.php::normalize and tests/test_parity)
  * open_export        - streaming reader for a gzipped JSONL export (URL or local file)
  * SCHEMA_SQL         - the SQLite schema of the mirror file

Python 3.10+, standard library only (orjson is used when installed, for speed).
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import math
import os
import re
import sys
import time
import unicodedata
import urllib.request
import zlib
from email.utils import parsedate_to_datetime
from typing import Any, Iterator

try:  # optional, 2-3x faster JSON parsing on the GitHub runner
    import orjson  # type: ignore

    def json_loads(b: bytes) -> Any:
        return orjson.loads(b)
except Exception:  # pragma: no cover - fallback path
    def json_loads(b: bytes) -> Any:
        return json.loads(b)


def json_dumps(obj: Any) -> str:
    """Compact JSON, same flags as the PHP app (unescaped unicode and slashes)."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


# Bump when the row format / normaliser changes: the server refuses patches built with a
# different schema than the installed full build.
MIRROR_SCHEMA_VERSION = 1
NORMALIZER_VERSION = 1

USER_AGENT = os.environ.get("MIRROR_USER_AGENT", "Tellidar-Mirror/1.0 (contact@tellidar.com)")

# Order = priority when the same barcode exists in two databases with the same last_modified_t.
# Export URLs verified on the projects' /data pages on 2026-12-05.
SOURCES: dict[str, dict[str, str]] = {
    "off": {
        "name": "Open Food Facts",
        "jsonl": "https://static.openfoodfacts.org/data/openfoodfacts-products.jsonl.gz",
        "delta_base": "https://static.openfoodfacts.org/data/delta/",
        "delta_prefix": "openfoodfacts_products_",
        "product_type": "food",
        "image_host": "images.openfoodfacts.org",
        "site": "https://world.openfoodfacts.org",
    },
    "obf": {
        "name": "Open Beauty Facts",
        "jsonl": "https://static.openbeautyfacts.org/data/openbeautyfacts-products.jsonl.gz",
        "delta_base": "https://static.openbeautyfacts.org/data/delta/",
        "delta_prefix": "openbeautyfacts_products_",
        "product_type": "beauty",
        "image_host": "images.openbeautyfacts.org",
        "site": "https://world.openbeautyfacts.org",
    },
    "opff": {
        "name": "Open Pet Food Facts",
        "jsonl": "https://static.openpetfoodfacts.org/data/openpetfoodfacts-products.jsonl.gz",
        "delta_base": "https://static.openpetfoodfacts.org/data/delta/",
        "delta_prefix": "openpetfoodfacts_products_",
        "product_type": "petfood",
        # [UNVERIFIED] image host for OPFF/OPF: assumed to follow the OFF pattern.
        "image_host": "images.openpetfoodfacts.org",
        "site": "https://world.openpetfoodfacts.org",
    },
    "opf": {
        "name": "Open Products Facts",
        "jsonl": "https://static.openproductsfacts.org/data/openproductsfacts-products.jsonl.gz",
        "delta_base": "https://static.openproductsfacts.org/data/delta/",
        "delta_prefix": "openproductsfacts_products_",
        "product_type": "product",
        "image_host": "images.openproductsfacts.org",
        "site": "https://world.openproductsfacts.org",
    },
}
SOURCE_PRIORITY = {s: i for i, s in enumerate(SOURCES)}

# Fields the app asks the live API for (app/src/Data/OffApiSource.php FOOD_FIELDS + BEAUTY_FIELDS),
# minus the computed image URLs (rebuilt below from `images`), plus `completeness`.
STRING_FIELDS = [
    "product_type", "product_name", "product_name_ar", "product_name_en", "product_name_fr",
    "generic_name", "generic_name_ar", "generic_name_en", "brands", "quantity", "serving_size",
    "serving_quantity_unit", "nutrition_data_per", "labels", "ingredients_text",
    "ingredients_text_ar", "ingredients_text_en", "ingredients_text_fr", "periods_after_opening", "lang",
]
TAG_FIELDS = [
    "categories_tags", "labels_tags", "ingredients_tags", "ingredients_analysis_tags", "additives_tags",
    "allergens_tags", "traces_tags", "countries_tags",
]
SCALAR_FIELDS = ["serving_quantity", "ingredients_n", "nova_group", "nutriscore_grade", "completeness"]

MAX_LEN = {"ingredients_text": 8000, "_default": 1000}

# Nutrients the app reads (Product::nutriment()/nutrimentServing()/declaredFvl(), Scoring/*).
# Anything else is dropped to keep the file small; add a key here when the app starts using it
# (the next weekly full build then carries it). The second group is display only (the nutrition
# table on the product page): it never enters a score.
NUTRIENTS = {
    "energy-kj", "energy-kcal", "energy", "fat", "saturated-fat", "carbohydrates", "sugars", "fiber",
    "proteins", "salt", "sodium", "polyols", "alcohol", "fruits-vegetables-legumes", "fruits-vegetables-nuts",
    "trans-fat", "cholesterol", "added-sugars", "potassium", "calcium", "iron", "vitamin-d", "vitamin-c", "caffeine",
}

# Popularity (2026-12-22): Open Food Facts counts how many different people scan a product in a year
# (`unique_scans_n`) and tags the yearly rank tiers, worldwide and per country: "top-1000-us-scans-2026".
# The payload keeps the count and the best recent tier of the countries below, as
#   "unique_scans_n": 46, "pop": {"w": 10000, "us": 50000, "gb": 1000}      ("w" = worldwide)
# The app uses it to decide which products come first (sitemaps, search, alternatives), never in a score.
POP_COUNTRIES = frozenset((
    "us", "gb", "ca", "au", "ie", "nz", "in", "za", "ph", "my", "sg",
    "eg", "sa", "ae", "ma", "dz", "tn", "jo", "lb", "kw", "qa", "bh", "om", "iq", "ly",
    "fr", "de", "es", "it",
))
_POP_RE = re.compile(r"^top-(\d{1,6})-(?:([a-z]{2})-)?scans-(\d{4})$")
_NUTR_KEY_RE = re.compile(r"^(?P<nid>[a-z0-9-]+?)(?P<prep>_prepared)?_(?P<per>100g|serving)$")
MAX_TAGS = 250

BARCODE_RE = re.compile(r"^\d{8,14}$")
SAFE_IMAGE_HOST_RE = re.compile(r"(^|\.)(openfoodfacts|openbeautyfacts|openproductsfacts|openpetfoodfacts)\.(org|net)$")
SELECTED_KEY_RE = re.compile(r"^front_([a-z]{2})$")


# --------------------------------------------------------------------------- extended JSON

def unwrap(v: Any) -> Any:
    """Undo MongoDB extended-JSON wrappers ({"$numberLong": "1"}, {"$date": ...}, {"$oid": ...}).

    The delta files are written by mongoexport (OFF /data page), whose default "relaxed" mode
    still wraps dates, ObjectIds and non-finite doubles; older mongoexport versions also wrapped
    64-bit integers. The full JSONL normally has plain values; unwrapping is harmless there.
    """
    if isinstance(v, dict):
        if len(v) == 1:
            (k, inner), = v.items()
            if k in ("$numberLong", "$numberInt"):
                try:
                    return int(inner)
                except (TypeError, ValueError):
                    return None
            if k in ("$numberDouble", "$numberDecimal"):
                try:
                    f = float(inner)
                    return f if math.isfinite(f) else None
                except (TypeError, ValueError):
                    return None
            if k == "$oid":
                return str(inner)
            if k == "$date":
                if isinstance(inner, dict):
                    inner = unwrap(inner)
                if isinstance(inner, (int, float)):
                    return int(inner // 1000)
                return str(inner)
        return {k: unwrap(x) for k, x in v.items()}
    if isinstance(v, list):
        return [unwrap(x) for x in v]
    return v


# --------------------------------------------------------------------------- helpers

def _num(v: Any) -> float | None:
    """PHP is_numeric() semantics for the values the app reads (rejects nan/inf, bools)."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        return f if math.isfinite(f) else None
    if isinstance(v, str):
        s = v.strip()
        if not s or not re.fullmatch(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?", s):
            return None
        f = float(s)
        return f if math.isfinite(f) else None
    return None


def _str(v: Any) -> str | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        v = str(v)
    if not isinstance(v, str):
        return None
    v = v.strip()
    return v or None


def _tags(v: Any) -> list[str]:
    if not isinstance(v, list):
        return []
    out: dict[str, None] = {}
    for t in v:
        if isinstance(t, str):
            t = t.strip().lower()
            if t:
                out.setdefault(t, None)  # de-duplicated, order kept
    return list(out)


def _cut(v: Any, n: int) -> str | None:
    s = _str(v)
    return s[:n] if s is not None else None


def _tag_display(tag: str) -> str:
    """'en:no-palm-oil' -> 'no palm oil' (used only when a 1004-schema record lost the plain field)."""
    return re.sub(r"^[a-z]{2,3}:", "", tag).replace("-", " ").strip()


# --------------------------------------------------------------------------- images

def split_barcode_path(code: str) -> str:
    """Image folder for a barcode (how-to-download-images doc): pad to 13 digits, 3/3/3/rest."""
    c = code.zfill(13) if len(code) < 13 else code
    m = re.match(r"^(...)(...)(...)(.*)$", c)
    return "/".join(m.groups()) if m else c


def front_image_urls(doc: dict, code: str, source: str) -> tuple[str | None, str | None]:
    """(image_front_url 400px, image_front_small_url 200px) like the API's computed fields.

    Handles both stored layouts: the flat one (images.front_fr.rev, product schema <= 1001) and
    the 1002+ one (images.selected.front.fr.rev). Prefers the product's main language, then
    en, ar, fr, then any language. Already-present URL fields win (some exports may carry them).
    """
    existing = _str(doc.get("image_front_url"))
    existing_small = _str(doc.get("image_front_small_url"))
    if existing:
        return existing, existing_small or existing
    images = doc.get("images")
    if not isinstance(images, dict):
        return None, None
    fronts: dict[str, Any] = {}
    selected = images.get("selected")
    if isinstance(selected, dict) and isinstance(selected.get("front"), dict):
        for lc, ref in selected["front"].items():
            if isinstance(ref, dict):
                fronts[str(lc)] = ref
    for k, ref in images.items():
        m = SELECTED_KEY_RE.match(str(k))
        if m and isinstance(ref, dict) and m.group(1) not in fronts:
            fronts[m.group(1)] = ref
    if not fronts:
        return None, None
    lang = _str(doc.get("lang")) or _str(doc.get("lc")) or ""
    order = [lang, "en", "ar", "fr"] + sorted(fronts)
    for lc in order:
        ref = fronts.get(lc)
        if not ref:
            continue
        rev = unwrap(ref.get("rev"))
        if isinstance(rev, float) and rev.is_integer():
            rev = int(rev)
        rev = str(rev).strip() if rev is not None else ""
        if not rev.isdigit():
            continue
        host = SOURCES[source]["image_host"]
        base = f"https://{host}/images/products/{split_barcode_path(code)}/front_{lc}.{rev}"
        return base + ".400.jpg", base + ".200.jpg"
    return None, None


def safe_image(url: str | None) -> str | None:
    """Same rule as Product::safeImage(): https/http on the OFF family of domains -> https URL."""
    if not url:
        return None
    m = re.match(r"^(https?)://([^/:?#]+)", url, re.I)
    if not m:
        return None
    if not SAFE_IMAGE_HOST_RE.search(m.group(2).lower()):
        return None
    return "https://" + url[len(m.group(1)) + 3:]


def ingredients_photo_time(doc: dict) -> int | None:
    """Upload time of the newest photo chosen as "ingredients" (any language): how old the label is that people read.

    Flat layout: images.ingredients_en.imgid -> images["<imgid>"].uploaded_t; 1002+ layout:
    images.selected.ingredients.en.imgid -> images.uploaded["<imgid>"].uploaded_t.
    """
    images = doc.get("images")
    if not isinstance(images, dict):
        return None
    ids = []
    sel = images.get("selected")
    if isinstance(sel, dict) and isinstance(sel.get("ingredients"), dict):
        ids += [r.get("imgid") for r in sel["ingredients"].values() if isinstance(r, dict)]
    ids += [r.get("imgid") for k, r in images.items() if str(k).startswith("ingredients_") and isinstance(r, dict)]
    up = images.get("uploaded") if isinstance(images.get("uploaded"), dict) else images
    best = 0
    for i in ids:
        i = unwrap(i)
        i = str(int(i)) if isinstance(i, float) and i.is_integer() else str(i)
        ref = up.get(i)
        t = _num(unwrap(ref.get("uploaded_t"))) if isinstance(ref, dict) else None
        if t and 1.3e9 < t < 4e9:
            best = max(best, int(t))
    return best or None


# --------------------------------------------------------------------------- popularity

def popularity(doc: dict, year: int) -> dict[str, Any]:
    """{"unique_scans_n": n, "pop": {"w": tier, "us": tier}}; keys only when known.

    Tier = the smallest N of the "top-N[-cc]-scans-YYYY" tags of this year and the last one (older
    years say nothing about what people buy now).
    """
    out: dict[str, Any] = {}
    n = _num(unwrap(doc.get("unique_scans_n")))
    if n is not None and n >= 1:
        out["unique_scans_n"] = int(n)
    best: dict[str, int] = {}
    tags = unwrap(doc.get("popularity_tags"))
    if isinstance(tags, list):
        for t in tags:
            m = _POP_RE.match(t) if isinstance(t, str) else None
            if not m or not year - 1 <= int(m.group(3)) <= year:
                continue
            cc = m.group(2) or "w"
            if cc != "w" and cc not in POP_COUNTRIES:
                continue
            tier = int(m.group(1))
            if tier > 0 and tier < best.get(cc, 1 << 31):
                best[cc] = tier
    if best:
        out["pop"] = dict(sorted(best.items()))
    return out


# --------------------------------------------------------------------------- nutrition

def slim_nutriments(doc: dict) -> dict[str, float]:
    """Keep only numeric '<nutrient>[_prepared]_100g' and '_serving' values (what Product reads).

    Product schema 1003 (OFF changelog: 'new nutrition facts structure') stores
    nutrition.aggregated_set instead of nutriments; it is converted back the way Product Opener's
    own convert_schema_1003_to_1002 does it, so the app sees what API v2 would return.
    """
    out: dict[str, float] = {}
    nutr = doc.get("nutriments")
    if isinstance(nutr, dict) and nutr:
        for k, v in nutr.items():
            m = _NUTR_KEY_RE.match(k) if isinstance(k, str) else None
            # (OFF's "-estimate-from-ingredients" keys are not in NUTRIENTS: METHODOLOGY 1.3)
            if not m or m.group("nid") not in NUTRIENTS:
                continue
            f = _num(v)
            if f is not None:
                out[k] = int(f) if f.is_integer() and abs(f) < 1e15 else f
        return out
    agg = doc.get("nutrition", {}).get("aggregated_set") if isinstance(doc.get("nutrition"), dict) else None
    if not isinstance(agg, dict) or not isinstance(agg.get("nutrients"), dict):
        return out
    prep = "_prepared" if agg.get("preparation") in ("prepared", "_prepared") else ""
    per = _str(agg.get("per")) or "100g"
    per_suffix = "_100g" if per in ("100g", "100ml") else "_" + per
    serving_q = _num(doc.get("serving_quantity"))
    for nid, ref in agg["nutrients"].items():
        if not isinstance(ref, dict):
            continue
        if nid not in NUTRIENTS or ref.get("source") == "estimate":
            continue
        f = _num(ref.get("value"))
        if f is None:
            continue
        f = int(f) if f.is_integer() and abs(f) < 1e15 else f
        out[f"{nid}{prep}{per_suffix}"] = f
        unit = (_str(ref.get("unit")) or "").lower()
        # Derive per-100 g from per-serving (OFF does this too, not for % / unitless, nor q <= 5).
        if per_suffix == "_serving" and serving_q and serving_q > 5 and unit not in ("", "%"):
            out[f"{nid}{prep}_100g"] = round(f * 100.0 / serving_q, 6)
    return out


def _nutr(n: dict, key: str) -> float | None:
    v = n.get(key + "_100g")
    f = _num(v)
    return None if f is None or f < 0 else f


def has_nutrition(n: dict, suffix: str = "") -> bool:
    """Port of Product::hasNutrition(): energy (or macro estimate), proteins, sugars, sat. fat, salt."""
    energy = _nutr(n, "energy-kj" + suffix)
    if energy is None:
        energy = _nutr(n, "energy-kcal" + suffix)
    if energy is None:
        energy = _nutr(n, "energy" + suffix)
    if energy is None:
        if None in (_nutr(n, "carbohydrates" + suffix), _nutr(n, "proteins" + suffix), _nutr(n, "fat" + suffix)):
            return False
    salt = _nutr(n, "salt" + suffix)
    if salt is None:
        salt = _nutr(n, "sodium" + suffix)
    return (_nutr(n, "proteins" + suffix) is not None and _nutr(n, "sugars" + suffix) is not None
            and _nutr(n, "saturated-fat" + suffix) is not None and salt is not None)


# --------------------------------------------------------------------------- text normaliser

_AR_MAP = {
    0x0640: None,      # tatweel
    0x0622: 0x0627, 0x0623: 0x0627, 0x0625: 0x0627, 0x0671: 0x0627,  # alef variants -> alef
    0x0649: 0x064A, 0x06CC: 0x064A,                                     # alef maksura, farsi yeh -> yeh
    0x0629: 0x0647,                                                     # ta marbuta -> heh
    0x0624: 0x0648, 0x0626: 0x064A,                                     # hamza on waw / yeh
    0x06A9: 0x0643,                                                     # keheh -> kaf
}
for _i in range(10):
    _AR_MAP[0x0660 + _i] = 0x30 + _i  # Arabic-Indic digits
    _AR_MAP[0x06F0 + _i] = 0x30 + _i  # Extended Arabic-Indic digits


def normalize_text(s: str | None) -> str:
    """Search normaliser. MUST stay identical to MirrorSource::normalize() in PHP.

    NFKC (Arabic presentation forms) -> lower case -> NFD -> drop all combining marks
    (Arabic harakat, shadda, sukun, superscript alef, Latin accents) -> map alef/ya/ta-marbuta/
    hamza-carrier variants, tatweel and Arabic digits -> everything that is not a letter or
    digit becomes a space -> collapse spaces.
    """
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", s).lower()
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = s.translate(_AR_MAP)
    s = "".join(ch if unicodedata.category(ch)[0] in "LN" else " " for ch in s)
    return " ".join(s.split())


def index_text(*parts: str | None) -> str:
    """Normalised text for the FTS index, de-duplicated, with an extra article-less form for Arabic
    words starting with the definite article (so 'حليب' also finds 'الحليب')."""
    seen: dict[str, None] = {}
    for p in parts:
        for tok in normalize_text(p).split():
            seen.setdefault(tok, None)
            if tok.startswith("ال") and len(tok) >= 4:
                seen.setdefault(tok[2:], None)
    return " ".join(seen)


def fts_query(q: str, max_terms: int = 8) -> str | None:
    """MATCH expression for a user query (Python twin of MirrorSource::ftsQuery)."""
    toks = normalize_text(q).split()[:max_terms]
    if not toks:
        return None
    return " ".join(f'"{t}"*' if len(t) >= 2 else f'"{t}"' for t in toks)


# --------------------------------------------------------------------------- product -> row

ROW_COLUMNS = [
    "barcode", "source", "status", "product_name", "product_name_ar", "product_name_en", "brands",
    "main_category", "image_url", "has_ingredients", "has_nutrition", "has_image", "off_last_modified",
    "payload", "fetched_at", "fts_names", "fts_brands",
]


def normalize_product(doc: Any, source: str, fetched_at: int, keep_empty: bool = False) -> tuple[dict | None, str]:
    """Raw export document -> (row, 'ok') or (None, reason).

    The row has the columns of the app's off_products table (app/src/Db/Schema.php), computed
    exactly like ProductRepository::store() does, plus fts_names / fts_brands. `payload` is the
    slim product object the app's Product class reads (same keys as an API v2 response).
    """
    if not isinstance(doc, dict):
        return None, "not_object"
    code = _str(unwrap(doc.get("code"))) or _str(unwrap(doc.get("_id")))
    if code is None or not BARCODE_RE.match(code):
        return None, "bad_code"

    raw: dict[str, Any] = {"code": code}
    for f in STRING_FIELDS:
        s = _str(unwrap(doc.get(f)))
        if s is not None:
            raw[f] = s[: MAX_LEN["ingredients_text"] if f.startswith("ingredients_text") else MAX_LEN["_default"]]
    if "lang" not in raw:
        lc = _str(doc.get("lc"))
        if lc:
            raw["lang"] = lc
    raw.setdefault("product_type", SOURCES[source]["product_type"])
    for f in TAG_FIELDS:
        t = _tags(unwrap(doc.get(f)))
        if t:
            raw[f] = t[:MAX_TAGS]
    for f in SCALAR_FIELDS:
        v = unwrap(doc.get(f))
        if isinstance(v, (int, float, str)) and not isinstance(v, bool) and str(v).strip() != "":
            if isinstance(v, float) and not math.isfinite(v):
                continue
            raw[f] = v.strip() if isinstance(v, str) else v
    # Product schema 1004 drops the plain comma-separated fields; rebuild the two the app reads.
    if "labels" not in raw and raw.get("labels_tags"):
        raw["labels"] = ", ".join(_tag_display(t) for t in raw["labels_tags"])[:1000]
    if "brands" not in raw:
        bt = _tags(unwrap(doc.get("brands_tags")))
        if bt:
            raw["brands"] = ", ".join(_tag_display(t) for t in bt)[:1000]
    lm = unwrap(doc.get("last_modified_t"))
    lm = int(lm) if isinstance(lm, (int, float)) and not isinstance(lm, bool) and lm > 0 else None
    if lm:
        raw["last_modified_t"] = lm
    photo = ingredients_photo_time(doc)
    if photo:
        raw["ingredients_photo_t"] = photo
    raw.update(popularity(doc, time.gmtime(fetched_at).tm_year))

    nutr = slim_nutriments(unwrap({"nutriments": doc.get("nutriments"), "nutrition": doc.get("nutrition"),
                                   "serving_quantity": doc.get("serving_quantity")}))
    agg = doc.get("nutrition", {}).get("aggregated_set") if isinstance(doc.get("nutrition"), dict) else None
    if nutr and "nutrition_data_per" not in raw and isinstance(agg, dict) and agg.get("preparation") not in ("prepared", "_prepared"):
        # Like Product Opener's 1003 -> 1002 downgrade: nutrition_data_per comes from the set's "per".
        raw["nutrition_data_per"] = "serving" if _str(unwrap(agg.get("per"))) == "serving" else "100g"
    if raw.get("nutrition_data_per") != "serving":
        # Product::nutrimentServing() only reads *_serving when data was entered per serving.
        nutr = {k: v for k, v in nutr.items() if not k.endswith("_serving")}
    if nutr:
        raw["nutriments"] = nutr
    # `images` is not unwrapped as a whole (it can be large); front_image_urls unwraps `rev` only.
    big, small = front_image_urls({"images": doc.get("images"), "lang": raw.get("lang"),
                                   "image_front_url": unwrap(doc.get("image_front_url")),
                                   "image_front_small_url": unwrap(doc.get("image_front_small_url"))}, code, source)
    big, small = safe_image(big), safe_image(small)  # never store links outside the OFF family
    if big:
        raw["image_front_url"] = big
    # The 200 px URL is only stored when it is not simply the 400 px one with ".200.": MirrorSource
    # (expandPayload) rebuilds it, which saves ~90 bytes per product.
    if small and not (big and big.endswith(".400.jpg") and small == big[:-8] + ".200.jpg"):
        raw["image_front_small_url"] = small

    # Derived columns, same rules as Product / ProductRepository::store().
    name_keys = ["product_name_en", "product_name", "product_name_fr", "product_name_ar", "generic_name_en", "generic_name"]
    has_name = any(raw.get(k) for k in name_keys)
    has_ingr = any(raw.get(k) for k in ("ingredients_text_en", "ingredients_text", "ingredients_text_fr", "ingredients_text_ar"))
    has_nutr = has_nutrition(nutr)
    front = safe_image(raw.get("image_front_url"))
    if not keep_empty and not (has_name or has_ingr or has_nutr or front):
        return None, "empty"
    cats = raw.get("categories_tags") or []
    row = {
        "barcode": code,
        "source": source,
        "status": "found",
        "product_name": _cut(raw.get("product_name"), 255),
        "product_name_ar": _cut(raw.get("product_name_ar"), 255),
        "product_name_en": _cut(raw.get("product_name_en"), 255),
        "brands": _cut(raw.get("brands"), 255),
        "main_category": cats[-1][:160] if cats else None,
        # Left empty in the mirror (the URL is in the payload); the app fills its own cache column.
        "image_url": None,
        "has_ingredients": 1 if has_ingr else 0,
        "has_nutrition": 1 if has_nutr else 0,
        "has_image": 1 if front else 0,
        "off_last_modified": lm,
        "payload": json_dumps(raw),
        "fetched_at": int(fetched_at),
        "fts_names": index_text(raw.get("product_name"), raw.get("product_name_ar"),
                                raw.get("product_name_en"), raw.get("product_name_fr")),
        "fts_brands": index_text(raw.get("brands")),
    }
    return row, "ok"


# --------------------------------------------------------------------------- SQLite schema

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS off_products (
    barcode TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'off',
    status TEXT NOT NULL DEFAULT 'found',
    product_name TEXT NULL,
    product_name_ar TEXT NULL,
    product_name_en TEXT NULL,
    brands TEXT NULL,
    main_category TEXT NULL,
    image_url TEXT NULL,
    has_ingredients INTEGER NOT NULL DEFAULT 0,
    has_nutrition INTEGER NOT NULL DEFAULT 0,
    has_image INTEGER NOT NULL DEFAULT 0,
    off_last_modified INTEGER NULL,
    payload TEXT NULL,
    fetched_at INTEGER NOT NULL,
    fts_names TEXT NOT NULL DEFAULT '',
    fts_brands TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_off_products_barcode ON off_products (barcode);
CREATE TABLE IF NOT EXISTS mirror_meta (k TEXT NOT NULL PRIMARY KEY, v TEXT NULL);
CREATE TABLE IF NOT EXISTS mirror_counts (source TEXT NOT NULL PRIMARY KEY, rows INTEGER NOT NULL);
"""

# External-content FTS5: the index stores no second copy of the text. The triggers keep it in
# sync when the server applies daily patches (UPSERT fires the UPDATE trigger).
FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS off_products_fts USING fts5(
    fts_names, fts_brands,
    content='off_products', content_rowid='rowid',
    tokenize='unicode61 remove_diacritics 2'
);
"""
TRIGGERS_SQL = """
CREATE TRIGGER IF NOT EXISTS off_products_ai AFTER INSERT ON off_products BEGIN
  INSERT INTO off_products_fts(rowid, fts_names, fts_brands) VALUES (new.rowid, new.fts_names, new.fts_brands);
END;
CREATE TRIGGER IF NOT EXISTS off_products_ad AFTER DELETE ON off_products BEGIN
  INSERT INTO off_products_fts(off_products_fts, rowid, fts_names, fts_brands) VALUES ('delete', old.rowid, old.fts_names, old.fts_brands);
END;
CREATE TRIGGER IF NOT EXISTS off_products_au AFTER UPDATE OF fts_names, fts_brands ON off_products BEGIN
  INSERT INTO off_products_fts(off_products_fts, rowid, fts_names, fts_brands) VALUES ('delete', old.rowid, old.fts_names, old.fts_brands);
  INSERT INTO off_products_fts(rowid, fts_names, fts_brands) VALUES (new.rowid, new.fts_names, new.fts_brands);
END;
"""

UPSERT_SQL = (
    "INSERT INTO off_products (" + ", ".join(ROW_COLUMNS) + ") VALUES (" + ", ".join("?" * len(ROW_COLUMNS)) + ") "
    "ON CONFLICT(barcode) DO UPDATE SET " + ", ".join(f"{c}=excluded.{c}" for c in ROW_COLUMNS if c != "barcode") +
    " WHERE off_products.off_last_modified IS NULL"
    " OR (excluded.off_last_modified IS NOT NULL AND excluded.off_last_modified > off_products.off_last_modified)"
)


# --------------------------------------------------------------------------- streaming input

class HashingReader(io.RawIOBase):
    """Wraps a binary stream: counts and sha256-hashes the (compressed) bytes as they pass."""

    def __init__(self, raw):
        self.raw = raw
        self.sha = hashlib.sha256()
        self.count = 0

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        data = self.raw.read(len(b))
        if not data:
            return 0
        n = len(data)
        b[:n] = data
        self.sha.update(data)
        self.count += n
        return n


class Export:
    """A streaming, gzip-decompressing reader for one JSONL(.gz) export (URL or local path)."""

    def __init__(self, spec: str, timeout: int = 120):
        self.spec = spec
        self.last_modified: int | None = None
        self.content_length: int | None = None
        if re.match(r"^https?://", spec):
            req = urllib.request.Request(spec, headers={"User-Agent": USER_AGENT})
            self._resp = urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 - fixed https URLs
            lm = self._resp.headers.get("Last-Modified")
            if lm:
                try:
                    self.last_modified = int(parsedate_to_datetime(lm).timestamp())
                except Exception:
                    pass
            cl = self._resp.headers.get("Content-Length")
            self.content_length = int(cl) if cl and cl.isdigit() else None
            raw = self._resp
        else:
            raw = open(spec, "rb")
            self._resp = raw
            self.last_modified = int(os.stat(spec).st_mtime)
            self.content_length = os.stat(spec).st_size
        self.hasher = HashingReader(raw)
        buffered = io.BufferedReader(self.hasher, buffer_size=1 << 20)
        gz = spec.endswith(".gz") or buffered.peek(2)[:2] == b"\x1f\x8b"
        # GzipFile handles multi-member files and raises EOFError on a truncated stream.
        self.stream = io.BufferedReader(gzip.GzipFile(fileobj=buffered), buffer_size=1 << 20) if gz else buffered

    def lines(self) -> Iterator[bytes]:
        for line in self.stream:
            if line.strip():
                yield line

    def finish(self) -> dict:
        """Call after reading everything: checks the byte count and returns hash info."""
        # Drain to make sure the hash covers the whole file.
        while self.hasher.read(1 << 20):
            pass
        if self.content_length is not None and self.hasher.count != self.content_length:
            raise IOError(f"{self.spec}: got {self.hasher.count} bytes, expected {self.content_length} (truncated download)")
        try:
            self._resp.close()
        except Exception:
            pass
        return {"bytes": self.hasher.count, "sha256": self.hasher.sha.hexdigest(), "last_modified": self.last_modified}


PAYLOAD_ENCODINGS = ("zlib", "json")


def encode_payload(payload_json: str, encoding: str) -> str | bytes:
    """Payload as stored in the SQLite file: zlib-compressed JSON (about -50 %) or plain JSON.
    PHP reads both: gzuncompress() undoes zlib.compress(); JSON text always starts with '{'."""
    if encoding == "zlib":
        return zlib.compress(payload_json.encode("utf-8"), 6)
    return payload_json


def decode_payload(v: str | bytes) -> dict:
    if isinstance(v, bytes):
        v = zlib.decompress(v).decode("utf-8") if v[:1] != b"{" else v.decode("utf-8")
    return json.loads(v)


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, file=sys.stderr, flush=True)
