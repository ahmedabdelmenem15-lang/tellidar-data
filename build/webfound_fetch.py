#!/usr/bin/env python3
"""Fetch step of the web finder (runs in GitHub Actions, which has open internet).

The hourly Claude task can search the web but cannot open pages when nobody is there to approve, so
the work is split:
  1. The Claude task searches each wanted barcode and writes candidate page URLs to
     webfound/candidates.jsonl  ({"barcode","urls":[...],"searched_at"}).
  2. This script opens those pages (robots.txt respected, one request per URL, small size cap) plus the
     Open Food Facts / Open Beauty Facts product APIs, and keeps ONLY short fact snippets: the
     ingredient list section, nutrition-table lines, the product name/brand/GTIN from JSON-LD, and
     whether the barcode itself appears on the page. Nothing else from the page is stored.
     Output: webfound/snippets/<barcode>.json
  3. The next Claude run reads the snippets, applies the strict same-product rules, and writes
     records.jsonl / misses.jsonl.

Usage: python build/webfound_fetch.py [--repo .] [--max 20] [--offline-html DIR]   (DIR: tests)
"""
from __future__ import annotations

import argparse
import gzip
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from datetime import datetime, timezone
from html.parser import HTMLParser

UA = "Mozilla/5.0 (compatible; TellidarBot/1.0; +https://tellidar.com/)"
MAX_BYTES = 3_000_000
TIMEOUT = 25
SNIP_ING = 1800
SNIP_NUT_LINES = 40
BARCODE_RE = re.compile(r"^\d{8,14}$")

ING_HEAD = re.compile(r"(?i)\b(?:full\s+|complete\s+)?(?:ingredients?|ingrédients|zutaten|ingredientes|ingredienti|inci)"
                      r"(?:\s+(?:overview|list|explained|declaration))?\b|المكونات|مكونات")
# words that mark site navigation / boilerplate, not an ingredient list
NAV_WORDS = re.compile(r"(?i)\b(login|log in|register|sign in|cart|checkout|menu|submenu|view all|shop|deals|clearance|"
                       r"products|categories|account|wishlist|subscribe|newsletter|zoom|add the|could you|missing|"
                       r"website|displayed|formulas|uploaded by|decode|we.re now|same site|click|learn more)\b")
# a line that starts the next section ends the ingredient list
STOP_HEAD = re.compile(r"(?i)^(allergen|contains\b|may contain|nutrition|directions|how to use|usage|warnings?|caution|"
                       r"storage|store\b|highlights|description|reviews?|skim through|ingredients explained|details|"
                       r"manufactured|distributed|made in|product of|net wt|size|price|add to cart|you may also|upc|gtin|sku|barcode)")
NUT_WORD = re.compile(
    r"(?i)\b(calories|energy|kcal|kj|total fat|fat|saturated|trans|cholesterol|sodium|salt|carbohydrate|"
    r"carbs|fiber|fibre|sugars?|added sugars|protein)\b"
)
NUMBER = re.compile(r"\d")
BLOCK_TAGS = {"p", "div", "li", "ul", "ol", "tr", "td", "th", "table", "br", "h1", "h2", "h3", "h4", "h5", "h6",
              "section", "article", "dd", "dt", "dl", "span", "strong", "b", "label", "summary", "details"}
NEWLINE_TAGS = BLOCK_TAGS - {"span", "strong", "b", "label", "td", "th"}


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def twins(code: str) -> list[str]:
    """Same product, other zero-padding (UPC-A / EAN-13 / GTIN-14)."""
    if len(code) == 8:          # EAN-8 is its own number space
        return [code]
    core = code.lstrip("0")
    out = {code}
    for n in (12, 13, 14):
        if len(core) <= n:
            out.add(core.rjust(n, "0"))
    return sorted(out, key=len)


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0
        self.title = ""
        self._in_title = False
        self.jsonld: list[str] = []
        self._in_ld = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg", "template"):
            a = dict(attrs)
            if tag == "script" and (a.get("type") or "").lower() == "application/ld+json":
                self._in_ld = True
            self.skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in NEWLINE_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg", "template"):
            self.skip = max(0, self.skip - 1)
            self._in_ld = False
        elif tag == "title":
            self._in_title = False
        elif tag in NEWLINE_TAGS:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" ")

    def handle_data(self, data):
        if self._in_ld:
            self.jsonld.append(data)
            return
        if self.skip:
            return
        if self._in_title:
            self.title += data
            return
        self.parts.append(data)


def page_text(raw_html: str) -> tuple[str, str, list]:
    p = _Text()
    try:
        p.feed(raw_html)
    except Exception:
        pass
    text = "".join(p.parts)
    lines = [re.sub(r"[ \t ]+", " ", ln).strip() for ln in text.split("\n")]
    lines = [ln for ln in lines if ln]
    ld = []
    for blob in p.jsonld:
        try:
            ld.append(json.loads(blob.strip()))
        except Exception:
            continue
    return "\n".join(lines), html.unescape(p.title.strip())[:200], ld


def _walk_ld(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk_ld(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk_ld(v)


def product_ld(ld: list) -> dict | None:
    for o in _walk_ld(ld):
        t = o.get("@type")
        types = t if isinstance(t, list) else [t]
        if "Product" in types:
            brand = o.get("brand")
            if isinstance(brand, dict):
                brand = brand.get("name")
            gtins = [str(o.get(k)) for k in ("gtin", "gtin8", "gtin12", "gtin13", "gtin14", "sku", "mpn") if o.get(k)]
            return {"name": str(o.get("name") or "")[:200], "brand": str(brand or "")[:120], "ids": gtins[:6]}
    return None


def ingredient_snippets(text: str) -> list[str]:
    """The ingredient list after an 'Ingredients' heading/label.

    Two page styles: the list on the same line (or one paragraph) after the label, or one ingredient
    per line (cosmetics sites list INCI items as separate elements). Lines are collected until the
    next section heading; one-per-line items are joined with commas."""
    lines = text.split("\n")
    out: list[str] = []
    for i, ln in enumerate(lines):
        m = ING_HEAD.search(ln)
        if not m:
            continue
        rest = ln[m.end():].lstrip(" :：-–").strip()
        parts = [rest] if rest else []
        j = i + 1
        while j < len(lines) and j <= i + 80 and sum(len(x) for x in parts) < SNIP_ING:
            nxt = lines[j]
            if STOP_HEAD.match(nxt) or ING_HEAD.match(nxt):
                break
            # a long prose line after a list that already looks complete ends it
            commas = sum(x.count(",") for x in parts)
            if parts and len(nxt) > 160 and commas >= 3:
                break
            # a list that ended with a full stop is complete
            if commas >= 3 and parts[-1].rstrip().endswith("."):
                break
            # nutrition-table rows ("Calories 190", "Total Fat 7g") are not ingredients
            if len(nxt) <= 40 and NUT_WORD.search(nxt) and NUMBER.search(nxt):
                break
            parts.append(nxt)
            j += 1
        if not parts:
            continue
        short = [x for x in parts if len(x) <= 60 and "," not in x.rstrip(",")]
        if len(parts) >= 4 and len(short) >= 0.7 * len(parts):
            chunk = ", ".join(x.strip().rstrip(",") for x in parts if x.strip(" ,"))
        else:
            chunk = " ".join(parts)
        chunk = re.sub(r"\s+", " ", chunk).strip(" ,")[:SNIP_ING]
        # an ingredient list has several comma-separated items, of ingredient-like length,
        # and no navigation / boilerplate words
        items = [x.strip() for x in re.split(r"[,،]", chunk) if x.strip()]
        if len(items) < 4 or chunk in out:
            continue
        if len(NAV_WORDS.findall(chunk)) >= 1:
            continue
        if any(ord(ch) > 0x2600 and not ("\u0600" <= ch <= "\u06ff") for ch in chunk):   # emoji / symbols
            continue
        avg = sum(len(x) for x in items) / len(items)
        if not (2 <= avg <= 45):
            continue
        out.append(chunk)
        if len(out) >= 3:
            break
    return out


def nutrition_lines(text: str) -> list[str]:
    out = []
    for ln in text.split("\n"):
        if len(ln) <= 90 and NUT_WORD.search(ln) and NUMBER.search(ln):
            out.append(ln)
            if len(out) >= SNIP_NUT_LINES:
                break
    return out


def summarize(url: str, raw: str, barcode: str) -> dict:
    text, title, ld = page_text(raw)
    codes = twins(barcode)
    prod = product_ld(ld)
    mentions = any(re.search(r"(?<!\d)" + re.escape(c) + r"(?!\d)", raw) for c in codes)
    return {
        "url": url,
        "title": title,
        "status": 200,
        "mentions_barcode": mentions,
        "jsonld_product": prod,
        "ingredients_snippets": ingredient_snippets(text),
        "nutrition_lines": nutrition_lines(text),
    }


_robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}


def allowed(url: str) -> bool:
    u = urllib.parse.urlsplit(url)
    base = f"{u.scheme}://{u.netloc}"
    if base not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            req = urllib.request.Request(base + "/robots.txt", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15) as r:
                rp.parse(r.read(200_000).decode("utf-8", "replace").splitlines())
            _robots[base] = rp
        except urllib.error.HTTPError as e:
            _robots[base] = None if e.code in (401, 403) else rp   # 404 etc.: no rules
            if e.code not in (401, 403):
                rp.parse([])
        except Exception:
            _robots[base] = None
    rp = _robots[base]
    return bool(rp and rp.can_fetch(UA, url))


def fetch(url: str) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,application/json;q=0.9",
                                               "Accept-Encoding": "gzip", "Accept-Language": "en,ar;q=0.8"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = r.read(MAX_BYTES + 1)[:MAX_BYTES]
            if r.headers.get("Content-Encoding") == "gzip":
                data = gzip.decompress(data)
            cs = r.headers.get_content_charset() or "utf-8"
            return r.status, data.decode(cs, "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return 0, ""


def open_db(barcode: str) -> dict:
    out = {}
    for name, host in (("off", "world.openfoodfacts.org"), ("obf", "world.openbeautyfacts.org")):
        st, body = fetch(f"https://{host}/api/v2/product/{barcode}.json?fields=code,product_name,brands,ingredients_text")
        try:
            j = json.loads(body) if st == 200 else {}
        except Exception:
            j = {}
        p = j.get("product") or {}
        out[name] = {"found": j.get("status") == 1, "name": (p.get("product_name") or "")[:200],
                     "brands": (p.get("brands") or "")[:120], "has_ingredients": bool((p.get("ingredients_text") or "").strip())}
        time.sleep(1)
    return out


def safe_url(u: str) -> bool:
    try:
        s = urllib.parse.urlsplit(u)
    except Exception:
        return False
    host = (s.hostname or "").lower()
    return s.scheme == "https" and "." in host and not host.endswith((".local", ".internal")) and not re.match(r"^[\d.]+$", host)


def update_names(wf: str, limit: int, lookup=None) -> int:
    """webfound/names.json: name/brand that Open Food Facts / Open Beauty Facts already know for each
    wanted barcode (often the product exists there without an ingredient list). The search step uses
    them to search by brand + product name, which works far better than searching bare digits."""
    lookup = lookup or open_db
    path = os.path.join(wf, "names.json")
    try:
        names = json.load(open(path, encoding="utf-8"))
    except Exception:
        names = {}
    wanted = []
    wp = os.path.join(wf, "wanted.txt")
    if os.path.exists(wp):
        wanted = [ln.strip() for ln in open(wp) if BARCODE_RE.match(ln.strip())]
    cutoff = time.time() - 7 * 86400
    done = 0
    for b in wanted:
        e = names.get(b)
        if e and datetime.fromisoformat(e["checked_at"].replace("Z", "+00:00")).timestamp() > cutoff:
            continue
        if done >= limit:
            break
        db = lookup(b)
        best = db["off"] if db["off"]["found"] else db["obf"]
        names[b] = {"name": best["name"], "brand": best["brands"], "in_off": db["off"]["found"],
                    "in_obf": db["obf"]["found"],
                    "has_ingredients": db["off"]["has_ingredients"] or db["obf"]["has_ingredients"],
                    "checked_at": now()}
        done += 1
    names = {k: names[k] for k in sorted(names)}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(names, fh, ensure_ascii=False, indent=1)
    return done


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=".")
    ap.add_argument("--max", type=int, default=20)
    ap.add_argument("--names", type=int, default=0, help="also refresh names.json for up to N wanted barcodes")
    ap.add_argument("--offline-html", default=None)
    a = ap.parse_args()
    wf = os.path.join(a.repo, "webfound")
    if a.names:
        print("names refreshed", update_names(wf, a.names))
    snip_dir = os.path.join(wf, "snippets")
    os.makedirs(snip_dir, exist_ok=True)
    cpath = os.path.join(wf, "candidates.jsonl")
    if not os.path.exists(cpath):
        print("no candidates")
        return 0
    latest: dict[str, dict] = {}
    for ln in open(cpath, encoding="utf-8"):
        ln = ln.strip()
        if not ln:
            continue
        try:
            c = json.loads(ln)
        except Exception:
            continue
        b = str(c.get("barcode", ""))
        if BARCODE_RE.match(b) and isinstance(c.get("urls"), list):
            latest[b] = c
    done = 0
    for b, c in latest.items():
        sp = os.path.join(snip_dir, b + ".json")
        if os.path.exists(sp):
            try:
                if json.load(open(sp)).get("searched_at") == c.get("searched_at"):
                    continue
            except Exception:
                pass
        if done >= a.max:
            break
        pages = []
        for u in [u for u in c["urls"] if isinstance(u, str) and safe_url(u)][:3]:
            if a.offline_html:
                fn = os.path.join(a.offline_html, re.sub(r"[^A-Za-z0-9]+", "_", u)[:120] + ".html")
                st, raw = (200, open(fn, encoding="utf-8").read()) if os.path.exists(fn) else (404, "")
            elif not allowed(u):
                pages.append({"url": u, "status": "robots_disallowed"})
                continue
            else:
                st, raw = fetch(u)
                time.sleep(2)
            if st != 200 or not raw:
                pages.append({"url": u, "status": st})
                continue
            pages.append(summarize(u, raw, b))
        out = {"barcode": b, "searched_at": c.get("searched_at"), "fetched_at": now(), "pages": pages,
               "open_db": ({} if a.offline_html else open_db(b))}
        with open(sp, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=1)
        done += 1
        print(b, [p.get("status") for p in pages])
    print("fetched", done)
    return 0


if __name__ == "__main__":
    sys.exit(main())
