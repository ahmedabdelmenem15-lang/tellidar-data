#!/usr/bin/env python3
"""
Synthetic exports that mimic the real Open Food Facts family formats (no network needed).

What is imitated (verified against the OFF docs, see README "Verified facts"):
  * full export  = gzipped JSONL, one MongoDB product document per line (field names as stored:
    code, _id, product_name_<lc>, brands, categories_tags, nutriments{<nid>_100g}, images, lang,
    last_modified_t ...). OFF's file is written as several gzip members: we do the same.
  * product schema variants that can coexist in one export: flat images (<= 1001) vs
    images.uploaded/selected (1002+), nutriments (<= 1002) vs nutrition.aggregated_set (1003),
    1004 records without the plain `labels` string.
  * delta export = <base>/index.txt listing <project>_products_<from>_<to>.json.gz, newest first;
    each file is mongoexport output (extended-JSON wrappers such as {"$numberLong": ".."}, {"$oid": ..}).
"""
from __future__ import annotations

import gzip
import json
import os
import random
import sys

T0 = 1_796_000_000  # "now" of the synthetic full export


def nutr(energy_kcal, fat, sat, carbs, sugars, fiber, proteins, salt):
    d = {"energy-kcal_100g": energy_kcal, "energy-kcal": energy_kcal, "energy-kcal_unit": "kcal",
         "fat_100g": fat, "saturated-fat_100g": sat, "carbohydrates_100g": carbs, "sugars_100g": sugars,
         "fiber_100g": fiber, "proteins_100g": proteins, "salt_100g": salt, "salt_unit": "g",
         "nova-group_100g": 4, "fruits-vegetables-nuts-estimate-from-ingredients_100g": 12.5}
    return d


def flat_images(lc, rev):
    return {"1": {"uploaded_t": T0 - 5000, "uploader": "x", "sizes": {"full": {"w": 1000, "h": 1000}}},
            f"front_{lc}": {"imgid": "1", "rev": str(rev), "sizes": {"200": {"w": 150, "h": 200}}}}


def nested_images(lc, rev):
    return {"uploaded": {"1": {"uploaded_t": T0 - 5000, "uploader": "x"}},
            "selected": {"front": {lc: {"imgid": 1, "rev": rev, "sizes": {"400": {"w": 300, "h": 400}}}}}}


def off_products() -> list:
    p = []
    # 1. Egyptian milk, Arabic with harakat + alef maksura, old (flat) schema.
    p.append({"_id": "6221007012345", "code": "6221007012345", "lang": "ar", "lc": "ar",
              "product_name": "الحَلِيبُ المراعى كامل الدسم", "product_name_ar": "الحَلِيبُ المراعى كامل الدسم",
              "product_name_en": "Almarai Full Fat Milk", "brands": "المراعي", "quantity": "1 L",
              "categories_tags": ["en:dairies", "en:milks", "en:whole-milks"], "labels_tags": ["en:halal"], "labels": "Halal",
              "ingredients_text_ar": "حليب بقري طازج كامل الدسم", "ingredients_text": "حليب بقري طازج كامل الدسم",
              "ingredients_tags": ["en:whole-milk"], "allergens_tags": ["en:milk"], "countries_tags": ["en:egypt"],
              "nutriments": nutr(61, 3.3, 2.1, 4.7, 4.7, 0, 3.2, 0.1), "nova_group": 1, "nutriscore_grade": "b",
              "images": flat_images("ar", 5), "last_modified_t": T0 - 1000, "completeness": 0.8,
              "states_tags": ["en:complete"], "editors_tags": ["a", "b"], "big_unused_field": "x" * 500})
    # 2. Nutella: 1002 images + 1003 nutrition + 1004 (no `labels` string).
    p.append({"_id": "3017620422003", "code": "3017620422003", "lang": "fr", "schema_version": 1004,
              "product_name": "Nutella", "product_name_fr": "Nutella", "product_name_en": "Nutella hazelnut spread",
              "brands": "Ferrero", "categories_tags": ["en:spreads", "en:hazelnut-spreads"],
              "labels_tags": ["en:no-palm-oil-free", "en:green-dot"],
              "ingredients_text_fr": "Sucre, huile de palme, NOISETTES 13%, cacao maigre 7,4%, LAIT écrémé en poudre 6,6%",
              "ingredients_text": "Sucre, huile de palme, NOISETTES 13%", "additives_tags": ["en:e322", "en:e322i"],
              "nutrition": {"aggregated_set": {"preparation": "as_sold", "per": "100g", "nutrients": {
                  "energy-kcal": {"value": 539, "unit": "kcal", "source": "packaging"},
                  "fat": {"value": 30.9, "unit": "g", "source": "packaging"},
                  "saturated-fat": {"value": 10.6, "unit": "g", "source": "packaging"},
                  "carbohydrates": {"value": 57.5, "unit": "g", "source": "packaging"},
                  "sugars": {"value": 56.3, "unit": "g", "source": "packaging"},
                  "proteins": {"value": 6.3, "unit": "g", "source": "packaging"},
                  "salt": {"value": 0.107, "unit": "g", "source": "packaging"},
                  "fiber": {"value": 3.1, "unit": "g", "source": "estimate"}}}},
              "images": nested_images("fr", 180), "last_modified_t": T0 - 500, "countries_tags": ["en:france", "en:saudi-arabia"]})
    # 3. UPC stored as 13 digits with a leading zero, 1003 nutrition per serving.
    p.append({"code": "0012000161155", "lang": "en", "product_name": "Pepsi Cola", "brands": "Pepsi",
              "categories_tags": ["en:beverages", "en:sodas", "en:colas"], "ingredients_text_en": "Carbonated water, sugar, caramel color",
              "serving_quantity": 355, "serving_size": "1 can (355 ml)",
              "nutrition": {"aggregated_set": {"per": "serving", "nutrients": {
                  "energy-kcal": {"value": 150, "unit": "kcal"}, "fat": {"value": 0, "unit": "g"},
                  "saturated-fat": {"value": 0, "unit": "g"}, "carbohydrates": {"value": 41, "unit": "g"},
                  "sugars": {"value": 41, "unit": "g"}, "proteins": {"value": 0, "unit": "g"},
                  "sodium": {"value": 0.03, "unit": "g"}}}},
              "images": flat_images("en", 12), "last_modified_t": {"$numberLong": str(T0 - 300)}})
    # 4. Arabic chocolate with ta marbuta, Arabic brand.
    p.append({"code": "6281006412345", "lang": "ar", "product_name_ar": "شوكولاتة بالبندق", "product_name": "شوكولاتة بالبندق",
              "brands": "جالكسي, Galaxy", "categories_tags": ["en:chocolates"], "ingredients_text_ar": "سكر، حليب، بندق ١٠٪",
              "images": flat_images("ar", 3), "last_modified_t": T0 - 200})
    # 5. Rice with alef-hamza, Arabic-Indic digits in the name.
    p.append({"code": "6223000123456", "lang": "ar", "product_name_ar": "أرز بسمتي ٥ كجم", "brands": "الضحى",
              "categories_tags": ["en:rices"], "last_modified_t": T0 - 150})
    # 6-8. Rejected records.
    p.append({"code": "abc123", "product_name": "bad code"})
    p.append({"code": "1234", "product_name": "too short"})
    p.append({"code": "4000000000001", "last_modified_t": T0 - 10})          # empty -> dropped
    # 9. Image-only product (kept: an image is useful).
    p.append({"code": "4000000000002", "images": flat_images("de", 1), "lang": "de", "last_modified_t": T0 - 20})
    # 10. Same barcode as an OBF record (OBF copy is older -> OFF wins) and as an OPF record (OPF newer -> OPF wins).
    p.append({"code": "5000000000010", "product_name": "Shared OFF newer", "last_modified_t": T0 - 50})
    p.append({"code": "5000000000011", "product_name": "Shared OFF older", "last_modified_t": T0 - 9000})
    # 11. Hostile values: non-OFF image URL, huge tag list, nan-ish strings.
    p.append({"code": "5000000000099", "product_name": "Evil", "image_front_url": "https://evil.example/x.jpg",
              "nutriments": {"sugars_100g": "nan", "salt_100g": "1e3", "fat_100g": True},
              "categories_tags": ["en:x"] * 600, "last_modified_t": T0 - 60})
    rnd = random.Random(42)
    for i in range(400):
        code = f"{7000000000000 + i:013d}"
        d = {"code": code, "product_name": f"Filler product {i}", "brands": rnd.choice(["Acme", "Juhayna", "جهينة", "Lipton"]),
             "lang": "en", "last_modified_t": T0 - 2000 - i}
        if i % 3 == 0:
            d["ingredients_text_en"] = "water, sugar"
        if i % 5 == 0:
            d["nutriments"] = nutr(40, 0, 0, 10, 10, 0, 0, 0)
        p.append(d)
    return p


def obf_products() -> list:
    return [
        {"code": "3600523614457", "product_type": "beauty", "lang": "ar", "product_name_ar": "كريم مرطّب للبشرة",
         "product_name_en": "Moisturising cream", "brands": "Nivea", "ingredients_text": "AQUA, GLYCERIN, PARFUM",
         "ingredients_tags": ["en:aqua", "en:glycerin", "en:parfum"], "periods_after_opening": "12 months",
         "images": flat_images("ar", 2), "last_modified_t": T0 - 700},
        {"code": "5000000000010", "product_name": "Shared OBF older", "last_modified_t": T0 - 5000},
    ] + [{"code": f"{8000000000000 + i:013d}", "product_name": f"Beauty filler {i}", "brands": "Dove",
          "product_type": "beauty", "last_modified_t": T0 - 3000 - i} for i in range(60)]


def opff_products() -> list:
    return [{"code": "3182550702409", "product_name": "Croquettes chat saumon", "brands": "Purina",
             "nutriments": {"proteins_100g": 34, "fat_100g": 12}, "images": flat_images("fr", 7), "last_modified_t": T0 - 800}] + \
           [{"code": f"{8100000000000 + i:013d}", "product_name": f"Pet filler {i}", "last_modified_t": T0 - 3000 - i} for i in range(30)]


def opf_products() -> list:
    return [{"code": "5000000000011", "product_name": "Shared OPF newer", "last_modified_t": T0 - 100},
            {"code": "7613035000017", "product_name": "Lampe LED", "brands": "Philips", "last_modified_t": T0 - 900}] + \
           [{"code": f"{8200000000000 + i:013d}", "product_name": f"Product filler {i}", "last_modified_t": T0 - 3000 - i} for i in range(30)]


def write_jsonl_gz(path: str, docs: list, members: int = 1, invalid_lines: int = 0) -> None:
    lines = [json.dumps(d, ensure_ascii=False) for d in docs] + ["{not json"] * invalid_lines
    os.makedirs(os.path.dirname(path), exist_ok=True)
    per = max(1, len(lines) // members + 1)
    with open(path, "wb") as f:
        for i in range(0, len(lines), per):  # several gzip members, like OFF's own files
            f.write(gzip.compress(("\n".join(lines[i:i + per]) + "\n").encode("utf-8"), mtime=0))


def make_exports(root: str, off_limit: int | None = None) -> dict[str, str]:
    off = off_products()
    if off_limit is not None:
        off = off[:off_limit]
    paths = {}
    for src, docs, members in (("off", off, 3), ("obf", obf_products(), 1), ("opff", opff_products(), 1), ("opf", opf_products(), 1)):
        paths[src] = os.path.join(root, f"{src}-products.jsonl.gz")
        write_jsonl_gz(paths[src], docs, members, invalid_lines=1 if src == "off" else 0)
    return paths


def make_deltas(root: str, with_day2: bool = False) -> dict[str, str]:
    """Delta folders like static.openfoodfacts.org/data/delta/ (index.txt newest first)."""
    dirs = {}
    off_files = [
        # Older than the watermark: listed but its rows must be ignored.
        (T0 - 200000, T0 - 100000, [{"code": "6221007012345", "product_name_ar": "OLD VERSION", "last_modified_t": T0 - 150000}]),
        (T0 - 100000, T0 + 50000, [
            # mongoexport style wrappers
            {"_id": {"$oid": "65f0c0ffee"}, "code": "3017620422003", "product_name": "Nutella Pâte à tartiner",
             "product_name_en": "Nutella hazelnut cocoa spread", "brands": "Ferrero",
             "nutriments": nutr(539, 30.9, 10.6, 57.5, 56.3, 0, 6.3, 0.107), "images": nested_images("fr", 181),
             "last_modified_t": {"$numberLong": str(T0 + 10000)}, "created_t": {"$date": {"$numberLong": "1500000000000"}}},
            {"code": "6224000999999", "lang": "ar", "product_name_ar": "عصير مانجو", "brands": "جهينة",
             "ingredients_text_ar": "مانجو، ماء، سكر", "last_modified_t": T0 + 20000},
            {"code": "bad", "last_modified_t": T0 + 20000},
        ]),
        (T0 + 50000, T0 + 90000, [
            {"code": "6224000999999", "lang": "ar", "product_name_ar": "عصير مانجو طبيعي", "brands": "جهينة",
             "ingredients_text_ar": "مانجو، ماء", "last_modified_t": T0 + 80000},
        ]),
    ]
    if with_day2:
        off_files.append((T0 + 90000, T0 + 130000, [
            {"code": "6221007012345", "lang": "ar", "product_name_ar": "حليب المراعي الجديد", "brands": "المراعي",
             "ingredients_text_ar": "حليب", "last_modified_t": T0 + 120000},
        ]))
    obf_files = [(T0 - 200000, T0 + 40000, [
        {"code": "3600523614457", "product_type": "beauty", "product_name_ar": "كريم مرطب جديد", "brands": "Nivea",
         "ingredients_text": "AQUA, GLYCERIN", "last_modified_t": {"$numberLong": str(T0 + 30000)}}])]
    for src, files in (("off", off_files), ("obf", obf_files)):
        d = os.path.join(root, "delta-" + src)
        os.makedirs(d, exist_ok=True)
        prefix = {"off": "openfoodfacts_products_", "obf": "openbeautyfacts_products_"}[src]
        names = []
        for frm, to, docs in files:
            n = f"{prefix}{frm}_{to}.json.gz"
            write_jsonl_gz(os.path.join(d, n), docs)
            names.append(n)
        with open(os.path.join(d, "index.txt"), "w") as f:
            f.write("\n".join(reversed(names)) + "\n")
        dirs[src] = d
    return dirs


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "samples"
    print(make_exports(out), make_deltas(out))
