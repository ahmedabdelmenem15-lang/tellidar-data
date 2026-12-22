#!/usr/bin/env python3
"""
Label records that USDA FoodData Central published after the last twice-yearly Branded Foods download.

The website and the API get new branded records every month; the CSV download only in April and October. This reads
the newest records from the public search API (https://fdc.nal.usda.gov/api-guide), newest first, until it reaches the date of
the download, and writes one JSON object per line. Public domain (CC0 1.0).

    python build/fdc_new.py --since 2026-10-29 --out out/fdc-new.jsonl.gz [--pages 28]

The key DEMO_KEY allows 30 requests an hour and 50 a day per address: enough for this (200 records a page).
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.request

URL = "https://api.nal.usda.gov/fdc/v1/foods/search?api_key="
KEEP = ("fdcId", "description", "gtinUpc", "publishedDate", "modifiedDate", "availableDate", "brandOwner", "brandName", "subbrandName", "ingredients",
        "marketCountry", "foodCategory", "dataSource", "packageWeight", "servingSize", "servingSizeUnit", "householdServingFullText", "discontinuedDate", "tradeChannels", "shortDescription")
NUTRIENTS = {1008, 1062, 1003, 1004, 1005, 2000, 1063, 1079, 1258, 1093}


def page(n: int, key: str) -> dict:
    body = json.dumps({"query": "", "dataType": ["Branded"], "pageSize": 200, "pageNumber": n, "sortBy": "publishedDate", "sortOrder": "desc"}).encode()
    req = urllib.request.Request(URL + key, data=body, headers={"Content-Type": "application/json", "User-Agent": os.environ.get("MIRROR_USER_AGENT", "Tellidar-Mirror/1.0")})
    with urllib.request.urlopen(req, timeout=90) as r:  # noqa: S310 - fixed https URL
        return json.load(r)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--pages", type=int, default=28)
    ap.add_argument("--start", type=int, default=1, help="first page (to go on where an earlier run met the rate limit)")
    ap.add_argument("--have", help="file of the earlier run: its records are kept")
    a = ap.parse_args()
    key = os.environ.get("FDC_API_KEY") or "DEMO_KEY"
    n = 0
    seen: dict[str, int] = {}
    ids: set[int] = set()
    old = []
    if a.have and os.path.exists(a.have):
        with gzip.open(a.have, "rt", encoding="utf-8") as f:
            old = [json.loads(line) for line in f]
    with gzip.open(a.out, "wt", encoding="utf-8") as f:
        for y in old:
            ids.add(y["fdcId"])
            f.write(json.dumps(y, ensure_ascii=False) + "\n")
            n += 1
            seen[y["publishedDate"][:10]] = seen.get(y["publishedDate"][:10], 0) + 1
        for i in range(a.start, a.start + a.pages):
            try:
                d = page(i, key)
            except urllib.error.HTTPError as e:
                print("stopped at page", i, e.code, e.read()[:300], file=sys.stderr)
                break
            print("page", i, len(d.get("foods") or []))
            foods = d.get("foods") or []
            if i == a.start:
                print("total hits", d.get("totalHits"), "fields", sorted(foods[0]) if foods else None)
            done = not foods or all(x.get("fdcId") in ids for x in foods)
            for x in foods:
                p = str(x.get("publishedDate") or "")[:10]
                if p and p <= a.since:
                    done = True
                    continue
                if x.get("fdcId") in ids:
                    continue
                ids.add(x.get("fdcId"))
                y = {k: x[k] for k in KEEP if x.get(k) not in (None, "", [])}
                y["n"] = {str(z["nutrientId"]): z.get("value") for z in x.get("foodNutrients") or [] if z.get("nutrientId") in NUTRIENTS}
                f.write(json.dumps(y, ensure_ascii=False) + "\n")
                n += 1
                seen[p] = seen.get(p, 0) + 1
            if done:
                break
            time.sleep(1)
    print("records", n, "by publication date", dict(sorted(seen.items())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
