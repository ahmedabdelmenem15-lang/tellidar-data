#!/usr/bin/env python3
"""
Scale benchmark (not part of the default test run): builds a mirror from N synthetic products
whose field sizes imitate a typical, fairly complete OFF record, and reports build speed and
bytes per row so storage on Hostinger can be extrapolated.

    python3 tests/bench_scale.py 200000 /tmp/bench
"""
from __future__ import annotations

import gzip
import json
import os
import random
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "build"))
import build_mirror  # noqa: E402

WORDS = ("sugar water salt milk flour palm oil cocoa hazelnut emulsifier lecithin soy wheat glucose syrup "
         "natural flavouring citric acid vitamin calcium starch yeast rice corn pepper tomato onion garlic").split()
AR = "حليب سكر ماء ملح دقيق زيت نخيل كاكاو بندق مستحلب صويا قمح جلوكوز نكهة طبيعية حمض الستريك فيتامين كالسيوم نشا".split()


def doc(i: int, rnd: random.Random) -> dict:
    code = f"{3000000000000 + i * 7919 % 10**12:013d}"
    ingr = ", ".join(rnd.choice(WORDS) for _ in range(rnd.randint(5, 40)))
    d = {
        "_id": code, "code": code, "lang": rnd.choice(["fr", "en", "de", "es", "ar"]),
        "product_name": " ".join(rnd.choice(WORDS) for _ in range(rnd.randint(2, 6))).title(),
        "brands": rnd.choice(["Carrefour", "Auchan", "Nestlé", "Danone", "المراعي", "Juhayna", "Kellogg's"]),
        "quantity": f"{rnd.randint(1, 1000)} g", "categories_tags": [f"en:cat-{rnd.randint(0, 3000)}" for _ in range(rnd.randint(2, 8))],
        "labels_tags": [f"en:label-{rnd.randint(0, 200)}" for _ in range(rnd.randint(0, 5))],
        "countries_tags": [rnd.choice(["en:france", "en:united-states", "en:egypt", "en:saudi-arabia"])],
        "last_modified_t": 1700000000 + i, "completeness": round(rnd.random(), 4),
        # bulk the real export carries and the mirror drops:
        "editors_tags": ["user%d" % rnd.randint(0, 10**6) for _ in range(5)], "states_tags": ["en:to-be-checked"] * 15,
        "ingredients": [{"id": "en:" + w, "text": w, "percent_estimate": 5.0} for w in ingr.split(", ")],
        "images": {"1": {"sizes": {"100": {"w": 75, "h": 100}, "400": {"w": 300, "h": 400}, "full": {"w": 900, "h": 1200}},
                         "uploaded_t": 1600000000, "uploader": "x"},
                   "front_fr": {"imgid": "1", "rev": str(rnd.randint(3, 40)), "sizes": {"200": {"w": 150, "h": 200}}}},
    }
    if rnd.random() < 0.6:
        d["ingredients_text"] = ingr
        d["ingredients_tags"] = ["en:" + w for w in ingr.split(", ")]
        d["ingredients_analysis_tags"] = ["en:palm-oil-free", "en:vegan", "en:vegetarian"]
        d["additives_tags"] = [f"en:e{rnd.randint(100, 999)}" for _ in range(rnd.randint(0, 6))]
        d["allergens_tags"] = ["en:milk"] if "milk" in ingr else []
    if rnd.random() < 0.1:
        d["product_name_ar"] = " ".join(rnd.choice(AR) for _ in range(3))
        d["ingredients_text_ar"] = "، ".join(rnd.choice(AR) for _ in range(12))
    if rnd.random() < 0.55:
        d["nutriments"] = {f"{k}{suf}": round(rnd.random() * 50, 2) for k in
                           ["energy-kcal", "energy-kj", "fat", "saturated-fat", "carbohydrates", "sugars", "fiber", "proteins", "salt", "sodium"]
                           for suf in ("_100g", "_serving", "_value", "", "_unit")}
        d["nova_group"] = rnd.randint(1, 4)
        d["nutriscore_grade"] = rnd.choice("abcde")
    return d


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 100000
    root = sys.argv[2] if len(sys.argv) > 2 else "/tmp/tellidar-bench"
    os.makedirs(root, exist_ok=True)
    src = os.path.join(root, "off.jsonl.gz")
    rnd = random.Random(1)
    t = time.time()
    with gzip.open(src, "wt", encoding="utf-8", compresslevel=1) as f:
        for i in range(n):
            f.write(json.dumps(doc(i, rnd), ensure_ascii=False) + "\n")
    print(f"generated {n:,} docs in {time.time() - t:.1f}s, export {os.path.getsize(src) / 1e6:.1f} MB gz")
    t = time.time()
    out = os.path.join(root, "out")
    rc = build_mirror.main(["--out-dir", out, "--source", f"off={src}", "--keep-db", "--integrity", "quick",
                            "--chunk-size", str(64 * 1024 * 1024)])
    dt = time.time() - t
    m = json.load(open(os.path.join(out, "manifest.json")))
    size = m["db"]["size"]
    gz = sum(p["gz_size"] for p in m["parts"])
    rows = m["total_rows"]
    print(json.dumps({"rc": rc, "rows": rows, "seconds": round(dt, 1), "rows_per_s": round(n / dt),
                      "db_bytes_per_row": round(size / rows), "gz_bytes_per_row": round(gz / rows),
                      "db_mb": round(size / 1e6, 1), "gz_mb": round(gz / 1e6, 1)}, indent=1))


if __name__ == "__main__":
    main()
