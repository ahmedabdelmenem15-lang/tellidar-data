#!/usr/bin/env python3
"""
Tests of the step that completes Open Food Facts rows with the maker's newest record at USDA
(build/usda.py: _plan_refresh, apply_refresh; build/delta.py --refresh). No network needed.

Run:  python3 tests/test_usda_refresh.py
"""
from __future__ import annotations

import csv
import gzip
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "build"))

import mirror_common as mc  # noqa: E402
import usda  # noqa: E402

T = 1782000000
DAY = 86400


def when(s: str) -> int:
    return usda._date_t(s)


def gtin(n: int) -> str:
    """A valid 13-digit code 0 04000 0xxxx c."""
    body = "004000%06d" % n
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return body + str((10 - total % 10) % 10)


A = "SUGAR, CORN SYRUP, RED 40, YELLOW 5."
B = "SUGAR, CORN SYRUP, COLOR (VEGETABLE JUICE, TURMERIC)."
OLD_N = {"energy-kcal_100g": 380, "fat_100g": 1.0, "saturated-fat_100g": 0, "carbohydrates_100g": 90, "sugars_100g": 60, "proteins_100g": 1, "sodium_100g": 0.1, "salt_100g": 0.25}


class RefreshTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="tellidar-refresh-")
        cls.csv = os.path.join(cls.tmp, "csv")
        os.makedirs(cls.csv)
        versions, food, nut = [], [], []

        def ver(fid, code, ing, mod, src="GDSN", name="RAINBOW CANDY", brand="CANDYLAND", kcal=380, sodium=100):
            versions.append({"fdc_id": fid, "brand_owner": "Candyland Inc.", "brand_name": brand, "subbrand_name": "", "gtin_upc": code, "ingredients": ing,
                             "serving_size": "30", "serving_size_unit": "g", "household_serving_fulltext": "", "branded_food_category": "Candy", "data_source": src,
                             "package_weight": "3 oz/85 g", "modified_date": mod, "available_date": mod, "market_country": "United States", "discontinued_date": "",
                             "preparation_state_code": "", "trade_channel": "", "short_description": ""})
            food.append({"fdc_id": fid, "data_type": "branded_food", "description": name, "food_category_id": "", "publication_date": mod})
            for nid, v in ((1008, kcal), (1003, 1), (1004, 1.0), (1005, 90), (2000, 60), (1258, 0), (1093, sodium)):
                nut.append({"fdc_id": fid, "nutrient_id": nid, "amount": v})

        ver(1, gtin(1), A, "2024-05-01")                                                     # fill
        ver(2, gtin(2), A, "2019-05-01"); ver(3, gtin(2), B, "2026-08-01", sodium=120)        # copy, old values
        ver(4, gtin(3), A, "2019-05-01"); ver(5, gtin(3), B, "2026-08-01", sodium=120)        # copy, values edited at OFF
        ver(6, gtin(4), A, "2019-05-01"); ver(7, gtin(4), B, "2026-08-01")                    # another text, photo of 2021
        ver(8, gtin(5), B, "2019-05-01"); ver(9, gtin(5), B, "2026-08-01")                    # the maker only sent the old list again
        ver(10, gtin(6), A, "2024-05-01", name="BLACK BEANS", brand="FARMER")                 # another product
        ver(11, gtin(7), A, "2024-05-01")                                                    # sold in Canada only
        ver(12, gtin(8), A, "2024-05-01")                                                    # same list
        for name, rows in (("branded_food", versions), ("food", food), ("food_nutrient", nut)):
            with open(os.path.join(cls.csv, name + ".csv"), "w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0]), quoting=csv.QUOTE_ALL)
                w.writeheader()
                w.writerows(rows)
        cls.docs = {
            1: {"product_name": "Rainbow candy", "countries_tags": ["en:united-states"], "allergens_tags": ["en:milk"]},
            2: {"product_name": "Rainbow Candy", "brands": "Candyland", "ingredients_text": "Sugar, corn syrup, red 40, yellow 5.", "ingredients_text_en": "Sugar, corn syrup, red 40, yellow 5.",
                "additives_tags": ["en:e129", "en:e102"], "ingredients_tags": ["en:sugar"], "nova_group": 4, "allergens_tags": ["en:soybeans"],
                "nutriments": {**OLD_N, "calcium_100g": 0.02}, "countries_tags": ["en:united-states"]},
            3: {"product_name": "Rainbow Candy", "ingredients_text": A, "nutriments": {**OLD_N, "energy-kcal_100g": 200, "sugars_100g": 30}, "countries_tags": ["en:united-states"]},
            4: {"product_name": "Rainbow Candy", "ingredients_text": "Sugar, glucose, colour", "countries_tags": ["en:united-states"], "nutriments": OLD_N, "last_modified_t": when("2026-10-01"),
                "images": {"ingredients_en": {"imgid": "7", "rev": "12"}, "7": {"uploaded_t": when("2021-03-05")}}},
            5: {"product_name": "Rainbow Candy", "ingredients_text": "Sugar, glucose, colour", "countries_tags": ["en:united-states"], "nutriments": OLD_N,
                "images": {"selected": {"ingredients": {"en": {"imgid": 7}}}, "uploaded": {"7": {"uploaded_t": when("2021-03-05")}}}},
            6: {"product_name": "Vanilla ice cream", "brands": "Snow", "countries_tags": ["en:united-states"]},
            7: {"product_name": "Rainbow candy", "countries_tags": ["en:canada"]},
            8: {"product_name": "Rainbow candy", "ingredients_text": A, "nutriments": OLD_N, "countries_tags": ["en:united-states"]},
        }
        cls.db = os.path.join(cls.tmp, "m.sqlite")
        con = sqlite3.connect(cls.db)
        con.executescript(mc.SCHEMA_SQL)
        for n, d in cls.docs.items():
            con.execute(mc.UPSERT_SQL, cls.row(n, d))
        # Published after the CSV files (build/fdc_new.py): the newest version of product 8.
        new = os.path.join(cls.tmp, "fdc-new.jsonl.gz")
        with gzip.open(new, "wt", encoding="utf-8") as f:
            f.write(json.dumps({"fdcId": 90, "description": "RAINBOW CANDY", "gtinUpc": "0" + gtin(8), "publishedDate": "2026-12-17", "modifiedDate": "2026-11-30",
                                "brandOwner": "Candyland Inc.", "brandName": "CANDYLAND", "ingredients": B, "marketCountry": "US", "foodCategory": "Candy", "dataSource": "GDSN",
                                "n": {"1008": 380, "1003": 1, "1004": 1.0, "1005": 90, "2000": 60, "1258": 0, "1093": 130}}) + "\n")
            # ... and its translation, which is no newer label.
            f.write(json.dumps({"fdcId": 91, "description": "RAINBOW CANDY", "gtinUpc": "0" + gtin(8), "publishedDate": "2026-12-18", "modifiedDate": "2026-12-01",
                                "brandOwner": "Candyland Inc.", "brandName": "CANDYLAND", "ingredients": "Ingredientes: Azcar, Jarabe de Maz. Contiene 2% o menos de: Sal, Colorante (jugo de verduras).",
                                "marketCountry": "US", "foodCategory": "Candy", "dataSource": "GDSN", "n": {}}) + "\n")
        cls.stats = usda.load(con, cls.csv, T, cls.tmp, new_records=new)
        con.commit()
        con.row_factory = sqlite3.Row
        cls.rows = {r["barcode"]: dict(r) for r in con.execute("SELECT * FROM off_products")}
        con.close()
        for r in cls.rows.values():
            r["p"] = mc.decode_payload(r["payload"])
        cls.entries = usda.read_refresh(os.path.join(cls.tmp, usda.REFRESH_NAME))

    @staticmethod
    def norm(n, d):
        row, why = mc.normalize_product({"code": gtin(n), "lang": "en", "last_modified_t": when("2022-01-01"), **d}, "off", T)
        assert why == "ok", why
        return row

    @classmethod
    def row(cls, n, d):
        r = cls.norm(n, d)
        r["payload"] = mc.encode_payload(r["payload"], "zlib")
        return tuple(r[c] for c in mc.ROW_COLUMNS)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_missing_list_is_filled(self):
        r = self.rows[gtin(1)]
        self.assertEqual("off", r["source"])
        self.assertEqual(A, r["p"]["ingredients_text_en"])
        self.assertEqual(A, r["p"]["ingredients_text"])
        self.assertEqual((1, 1), (r["has_ingredients"], r["has_nutrition"]))
        self.assertEqual("Candyland", r["p"]["brands"])
        self.assertIn("candyland", r["fts_brands"])
        self.assertEqual("3 oz/85 g", r["p"]["quantity"])
        self.assertEqual(["en:milk"], r["p"]["allergens_tags"])
        self.assertEqual("fill", r["p"]["usda"]["kind"])
        self.assertEqual("2024-05-01", r["p"]["usda"]["modified"])
        self.assertEqual({"ingredients", "nutrition", "quantity", "brands"}, set(r["p"]["usda"]["gave"]))
        self.assertEqual(when("2022-01-01"), r["off_last_modified"])  # the daily patch still knows which edit is newer

    def test_copy_of_an_old_record_is_renewed(self):
        p = self.rows[gtin(2)]["p"]
        self.assertEqual(B, p["ingredients_text_en"])
        for gone in ("additives_tags", "ingredients_tags", "nova_group"):
            self.assertNotIn(gone, p)
        self.assertEqual(["en:soybeans"], p["allergens_tags"])
        self.assertAlmostEqual(0.12, p["nutriments"]["sodium_100g"])
        self.assertEqual(0.02, p["nutriments"]["calcium_100g"])  # the maker's table here has no calcium: ours stays
        self.assertEqual("copy", p["usda"]["kind"])

    def test_values_edited_by_a_volunteer_stay(self):
        p = self.rows[gtin(3)]["p"]
        self.assertEqual(B, p["ingredients_text_en"])
        self.assertEqual(200, p["nutriments"]["energy-kcal_100g"])
        self.assertNotIn("nutrition", p["usda"]["gave"])

    def test_newer_list_than_the_photo(self):
        p = self.rows[gtin(4)]["p"]
        self.assertEqual(when("2021-03-05"), p["ingredients_photo_t"])
        self.assertEqual(B, p["ingredients_text_en"])
        self.assertEqual("newer", p["usda"]["kind"])
        # The record is of 2026, but its list is the one of 2019: the photo of 2021 is newer.
        p = self.rows[gtin(5)]["p"]
        self.assertEqual(when("2021-03-05"), p["ingredients_photo_t"])
        self.assertEqual("Sugar, glucose, colour", p["ingredients_text"])

    def test_left_alone(self):
        self.assertNotIn("usda", self.rows[gtin(6)]["p"])
        self.assertNotIn("usda", self.rows[gtin(7)]["p"])
        self.assertEqual(1, self.stats["off_other_name"])
        self.assertEqual(8, len(self.rows))

    def test_record_published_after_the_download(self):
        p = self.rows[gtin(8)]["p"]
        self.assertEqual(B, p["ingredients_text"])
        self.assertAlmostEqual(0.13, p["nutriments"]["sodium_100g"])
        self.assertEqual("2026-11-30", p["usda"]["modified"])
        self.assertEqual("United States", p["usda"]["market_country"])
        self.assertEqual((2, "2026-12-18"), (self.stats["new_records"], self.stats["new_records_until"]))

    def test_daily_patch_repeats_it_until_the_text_is_edited(self):
        row = self.norm(2, {**self.docs[2], "last_modified_t": T, "categories_tags": ["en:candies"]})
        self.assertTrue(usda.refresh_patch_row(row, self.entries[gtin(2)]))
        p = json.loads(row["payload"])
        self.assertEqual(B, p["ingredients_text_en"])
        self.assertEqual(["en:candies"], p["categories_tags"])
        self.assertEqual("en:candies", row["main_category"])
        edited = self.norm(2, {**self.docs[2], "last_modified_t": T, "ingredients_text": "Sugar only", "ingredients_text_en": "Sugar only"})
        self.assertFalse(usda.refresh_patch_row(edited, self.entries[gtin(2)]))
        filled = self.norm(1, {**self.docs[1], "last_modified_t": T, "ingredients_text": "Sugar, water"})
        self.assertFalse(usda.refresh_patch_row(filled, self.entries[gtin(1)]))

    def test_markup_in_a_label_text(self):
        self.assertEqual("SOY LECITHIN, ARTIFICIAL COLOR, YELLOW 5. *PHENYLKETONURICS", usda.clean_text("SOY LECITHIN,&nbsp;ARTIFICIAL COLOR,&nbsp;YELLOW 5.<br><b>&nbsp;*PHENYLKETONURICS</b>"))
        self.assertEqual("SUGAR, <2% SALT & SPICE", usda.clean_text("SUGAR, <2% SALT &amp; SPICE"))
        self.assertIsNone(usda.clean_text(" "))

    def test_spanish_only(self):
        self.assertTrue(usda.is_spanish("Ingredientes: Avena Integral, Azcar, Maz Integral. Contiene 2% o menos de: Sal"))
        self.assertFalse(usda.is_spanish("WATER, SUGAR / AGUA, AZUCAR, SAL, LECHE, HARINA"))
        self.assertFalse(usda.is_spanish("SMOKED MUSSELS, SALT"))

    def test_key(self):
        self.assertEqual(usda.key_hash("INGREDIENTS: SUGAR, SALT."), usda.key_hash("Sugar (salt)"))
        self.assertEqual("", usda.key_hash(""))
        self.assertEqual("", usda.key_hash(None))


if __name__ == "__main__":
    unittest.main(verbosity=1)
