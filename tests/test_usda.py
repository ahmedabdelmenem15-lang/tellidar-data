#!/usr/bin/env python3
"""
Tests of the optional USDA FoodData Central (Branded Foods) source of the mirror, on the small
fixture in tests/usda_samples/ (same CSV layout as the official download). No network needed.

Run:  python3 tests/test_usda.py     (needs python3; php for the app read-back test)
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "build"))
sys.path.insert(0, HERE)

import build_mirror  # noqa: E402
import delta  # noqa: E402
import make_samples as ms  # noqa: E402
import mirror_common as mc  # noqa: E402
import usda  # noqa: E402

SAMPLES = os.path.join(HERE, "usda_samples")
PHP = shutil.which("php")
APP_MIRROR = os.path.join(os.path.dirname(ROOT), "app", "src", "Data", "MirrorSource.php")


def rows_by_barcode(db: str) -> dict[str, dict]:
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    out = {r["barcode"]: dict(r) for r in con.execute("SELECT * FROM off_products")}
    con.close()
    for r in out.values():
        r["payload"] = mc.decode_payload(r["payload"])
    return out


class UsdaUnitTest(unittest.TestCase):
    def test_gtin_normalisation(self):
        # 12-digit UPC-A, 14-digit zero-padded GTIN and 13-digit EAN of one product -> one form.
        for raw in ("016000275287", "00016000275287", "0016000275287", " 0016000275287 "):
            self.assertEqual("0016000275287", usda.normalize_gtin(raw))
        self.assertEqual("10012345678902", usda.normalize_gtin("10012345678902"))  # GTIN-14 indicator kept
        self.assertEqual("96385074", usda.normalize_gtin("96385074"))              # EAN-8 stays EAN-8
        self.assertIsNone(usda.normalize_gtin("041196910750"))                      # bad check digit
        self.assertIsNone(usda.normalize_gtin("1234"))
        self.assertIsNone(usda.normalize_gtin(""))
        self.assertEqual(["0016000275287", "016000275287", "00016000275287"], usda.twins("0016000275287"))

    def test_discover_latest_release(self):
        html = ('<a href="/fdc-datasets/FoodData_Central_branded_food_csv_2026-04-30.zip">Apr</a>'
                '<a href="https://fdc.nal.usda.gov/fdc-datasets/FoodData_Central_branded_food_csv_2026-10-29.zip">Oct</a>'
                '<a href="/fdc-datasets/FoodData_Central_branded_food_json_2026-10-29.zip">json</a>'
                '<a href="/fdc-datasets/FoodData_Central_csv_2026-10-29.zip">all</a>')
        self.assertEqual(("https://fdc.nal.usda.gov/fdc-datasets/FoodData_Central_branded_food_csv_2026-10-29.zip", "2026-10-29"),
                         usda.discover_latest(html))
        self.assertIsNone(usda.discover_latest("<html>nothing</html>"))
        with self.assertRaises(SystemExit):
            usda.download("https://example.com/FoodData_Central_branded_food_csv_2026-10-29.zip", tempfile.mkdtemp())

    def test_categories_only_score_relevant(self):
        self.assertEqual(["en:beverages"], usda.category_tags("Soda", "CARBONATED WATER, SUGAR"))
        self.assertEqual(["en:beverages", "en:waters"], usda.category_tags("Water", "PURIFIED WATER."))
        self.assertEqual(["en:beverages"], usda.category_tags("Water", "WATER, SUGAR, NATURAL FLAVOR"))  # never plain water
        self.assertEqual(["en:beverages", "en:milks"], usda.category_tags("Milk", "MILK"))
        self.assertEqual([], usda.category_tags("Powdered Drinks", ""))
        self.assertEqual(["en:cheeses"], usda.category_tags("Cheese", ""))
        self.assertEqual(["en:fats", "en:vegetable-oils"], usda.category_tags("Vegetable & Cooking Oils", ""))
        self.assertEqual(["en:baby-foods"], usda.category_tags("Baby/Infant Foods/Beverages", ""))
        self.assertEqual([], usda.category_tags("Cereal", ""))
        # The GDSN name of soda and juice once matched "alcoholic" (found 2026-12-22 on Sprite).
        self.assertEqual(["en:beverages"], usda.category_tags("Non Alcoholic Beverages - Ready to Drink", "CARBONATED WATER, SUGAR"))
        self.assertEqual(["en:beverages"], usda.category_tags("Non Alcoholic Beverages \u2013 Ready to Drink", "WATER"))
        self.assertEqual(["en:alcoholic-beverages"], usda.category_tags("Alcoholic Beverages", ""))
        self.assertEqual("Cheerios Cereal", usda.display_case("CHEERIOS CEREAL"))
        self.assertEqual("Hellmann's Real", usda.display_case("HELLMANN'S REAL"))
        self.assertEqual("Aged Cheddar", usda.display_case("Aged Cheddar"))


    def test_net_carbohydrate_never_below_the_sugars(self):
        rows = [("carbohydrates", "205", 7.0), ("fiber", "291", 3.0), ("sugars", "269", 5.0)]
        out = usda._nutrients(rows, {"nutrient_conflicts": 0, "nutrient_implausible": 0})
        self.assertEqual(5, out["carbohydrates_100g"])
        self.assertTrue(usda.plausible({"energy-kcal_100g": 333, "fat_100g": 13.3, "carbohydrates_100g": 60, "proteins_100g": 2}))
        self.assertFalse(usda.plausible({"energy-kcal_100g": 33, "fat_100g": 13.3, "carbohydrates_100g": 60, "proteins_100g": 2}))


class UsdaBuildTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="tellidar-usda-test-")
        cls.exports = ms.make_exports(os.path.join(cls.tmp, "samples"))
        cls.out = os.path.join(cls.tmp, "build")
        rc = build_mirror.main(["--out-dir", cls.out, "--chunk-size", "65536", "--keep-db", "--workers", "1",
                                "--source", f"off={cls.exports['off']}", "--source", f"obf={cls.exports['obf']}",
                                "--usda", SAMPLES, "--min-rows", "usda=5",
                                "--usda-release-url", "https://fdc.nal.usda.gov/fdc-datasets/FoodData_Central_branded_food_csv_2026-10-29.zip"])
        assert rc == 0, rc
        cls.db = os.path.join(cls.out, build_mirror.DB_NAME)
        cls.rows = rows_by_barcode(cls.db)
        with open(os.path.join(cls.out, "manifest.json"), encoding="utf-8") as f:
            cls.manifest = json.load(f)

    @classmethod
    def tearDownClass(cls):
        if not os.environ.get("KEEP_TMP"):
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def usda_rows(self):
        return {k: v for k, v in self.rows.items() if v["source"] == "usda"}

    def test_off_wins_and_only_new_barcodes_are_added(self):
        u = self.usda_rows()
        # 012000161155 is the UPC-A twin of OFF's 0012000161155: the OFF row stays, no USDA row.
        self.assertEqual("off", self.rows["0012000161155"]["source"])
        self.assertNotIn("012000161155", self.rows)
        self.assertEqual({"0016000275287", "0078000001235", "0069000007891", "0099000012342", "10012345678902", "0070000001116"}, set(u))
        st = self.manifest["sources"]["usda"]
        self.assertEqual(1, st["in_off_family"])
        self.assertEqual(1, st["bad_gtin"])
        self.assertEqual(1, st["empty"])                 # name only: no row
        self.assertEqual(1, st["superseded_versions"])   # older Cheerios version
        self.assertEqual(1, st["discontinued"])
        self.assertEqual(6, st["rows"])
        self.assertEqual("CC0-1.0", st["licence"])
        self.assertIn("USDA FoodData Central", self.manifest["licence"]["usda"])
        self.assertEqual(6, self.manifest["sources"]["usda"]["kept"])

    def test_newest_version_per_gtin_and_payload(self):
        r = self.rows["0016000275287"]
        p = r["payload"]
        self.assertEqual("Cheerios Cereal", p["product_name"])       # newest publication_date, not "OLD CHEERIOS"
        self.assertEqual("Cheerios", p["brands"])
        self.assertTrue(p["ingredients_text"].startswith("WHOLE GRAIN OATS, CORN STARCH"))
        self.assertEqual("en", p["lang"])
        self.assertEqual("food", p["product_type"])
        self.assertEqual("100g", p["nutrition_data_per"])
        n = p["nutriments"]
        self.assertEqual(359, n["energy-kcal_100g"])
        self.assertEqual(12.8, n["proteins_100g"])
        self.assertEqual(5.13, n["sugars_100g"])
        self.assertEqual(1.28, n["saturated-fat_100g"])
        self.assertAlmostEqual(0.487, n["sodium_100g"])               # 487 mg -> g
        self.assertAlmostEqual(1.2175, n["salt_100g"])                # sodium x 2.5
        self.assertNotIn("calcium_100g", n)
        self.assertAlmostEqual(64.1, n["carbohydrates_100g"])      # US total carbohydrate 74.4 minus fibre 10.3 (EU convention)
        self.assertEqual(10.3, n["fiber_100g"])
        self.assertEqual(20, p["serving_quantity"])
        self.assertEqual("3/4 cup (20g) (20 g)", p["serving_size"])
        self.assertEqual("8.9 oz/252 g", p["quantity"])
        self.assertEqual(["en:united-states"], p["countries_tags"])
        self.assertEqual(1002, p["usda"]["fdc_id"])
        self.assertEqual("2023-04-27", p["usda"]["published"])
        self.assertNotIn("categories_tags", p)                       # "Cereal" does not change the score
        self.assertNotIn("image_front_url", p)
        self.assertEqual((1, 1, 0), (r["has_ingredients"], r["has_nutrition"], r["has_image"]))
        self.assertIsNone(r["off_last_modified"])                    # an OFF patch row always replaces it
        self.assertEqual(1677628800, p["last_modified_t"])            # modified_date 2023-03-01

    def test_beverages_water_conflicts_and_implausible_values(self):
        cola = self.rows["0078000001235"]["payload"]
        self.assertEqual(["en:beverages"], cola["categories_tags"])
        self.assertEqual("ml", cola["serving_quantity_unit"])
        self.assertEqual(["en:beverages", "en:waters"], self.rows["0069000007891"]["payload"]["categories_tags"])
        cheese = self.rows["0099000012342"]["payload"]
        self.assertEqual(["en:cheeses"], cheese["categories_tags"])
        self.assertEqual(["en:new-zealand"], cheese["countries_tags"])
        self.assertNotIn("proteins_100g", cheese["nutriments"])      # two different amounts: dropped
        self.assertNotIn("fat_100g", cheese["nutriments"])           # 250 g per 100 g: impossible, dropped
        self.assertEqual(1686, cheese["nutriments"]["energy-kj_100g"])
        st = self.manifest["sources"]["usda"]
        self.assertEqual(1, st["nutrient_conflicts"])
        self.assertEqual(1, st["nutrient_implausible"])
        self.assertEqual(["en:fats", "en:vegetable-oils"], self.rows["10012345678902"]["payload"]["categories_tags"])

    def test_search_index_covers_usda_rows(self):
        con = sqlite3.connect(self.db)
        hits = [r[0] for r in con.execute("SELECT p.barcode FROM off_products_fts JOIN off_products p ON p.rowid = off_products_fts.rowid "
                                          "WHERE off_products_fts MATCH ?", (mc.fts_query("cheerios general mills"),))]
        con.close()
        self.assertEqual(["0016000275287"], hits)

    def test_zip_input_gives_the_same_rows(self):
        z = os.path.join(self.tmp, "FoodData_Central_branded_food_csv_2026-10-29.zip")
        with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in os.listdir(SAMPLES):
                zf.write(os.path.join(SAMPLES, f), "FoodData_Central_branded_food_csv_2026-10-29/" + f)
        out = os.path.join(self.tmp, "build-zip")
        rc = build_mirror.main(["--out-dir", out, "--chunk-size", "65536", "--keep-db", "--workers", "1",
                                "--source", f"off={self.exports['off']}", "--source", f"obf={self.exports['obf']}", "--usda", z])
        self.assertEqual(0, rc)
        rows = rows_by_barcode(os.path.join(out, build_mirror.DB_NAME))
        self.assertEqual({k: v["payload"] for k, v in self.usda_rows().items()},
                         {k: v["payload"] for k, v in rows.items() if v["source"] == "usda"})
        with open(os.path.join(out, "manifest.json"), encoding="utf-8") as f:
            m = json.load(f)
        self.assertEqual("2026-10-29", m["sources"]["usda"]["release_date"])
        self.assertEqual(64, len(m["sources"]["usda"]["export_sha256"]))

    def test_off_delta_row_replaces_a_usda_row(self):
        # Same upsert rule as the delta build and server/import.php: a row without last-modified time loses.
        db = os.path.join(self.tmp, "replace.sqlite")
        shutil.copy(self.db, db)
        doc = {"code": "0078000001235", "product_name": "Cola (OFF)", "brands": "Cola Co", "last_modified_t": 1796000500,
               "ingredients_text": "water, sugar", "lang": "en"}
        row, why = mc.normalize_product(doc, "off", 1796000600)
        self.assertEqual("ok", why)
        con = sqlite3.connect(db)
        con.execute(mc.UPSERT_SQL, tuple(row[c] for c in mc.ROW_COLUMNS))
        con.commit()
        self.assertEqual(("off", "Cola (OFF)"), con.execute("SELECT source, product_name FROM off_products WHERE barcode = '0078000001235'").fetchone())
        con.close()
        with open(os.path.join(ROOT, "server", "import.php"), encoding="utf-8") as f:
            imp = f.read()
        self.assertIn("WHERE off_products.off_last_modified IS NULL", imp)

    def test_delta_ignores_the_usda_source(self):
        deltas = ms.make_deltas(os.path.join(self.tmp, "samples"))
        with open(os.path.join(self.out, "index.json"), encoding="utf-8") as f:
            index = json.load(f)
        self.assertIn("usda", index["manifest"]["sources"])
        idx = os.path.join(self.tmp, "index-usda.json")
        with open(idx, "w", encoding="utf-8") as f:
            json.dump(index, f)
        old = {s: mc.SOURCES[s]["delta_base"] for s in mc.SOURCES}
        try:
            for s in mc.SOURCES:
                mc.SOURCES[s]["delta_base"] = deltas.get(s, deltas["off"])
            rc = delta.main(["--index", idx, "--out-dir", os.path.join(self.tmp, "delta-out")])
        finally:
            for s, v in old.items():
                mc.SOURCES[s]["delta_base"] = v
        self.assertIn(rc, (0, 4))  # no KeyError for "usda" (it has no delta files)

    def test_guard_allows_usda_churn_but_not_a_collapse(self):
        prev = {"sources": {"off": {"rows": 100}, "usda": {"rows": 1000}}, "total_rows": 1100}
        self.assertEqual([], build_mirror.guard({"off": 100, "usda": 800}, 900, prev, 0.05, {}))
        probs = build_mirror.guard({"off": 100, "usda": 500}, 600, prev, 0.05, {})
        self.assertTrue(any(p.startswith("usda:") for p in probs))
        self.assertTrue(build_mirror.guard({"off": 100}, 100, prev, 0.05, {}))  # USDA missing from a build: refused
        self.assertEqual(["usda: 6 rows < minimum 7"], build_mirror.guard({"usda": 6}, 6, None, 0.05, {"usda": 7}))

    @unittest.skipUnless(PHP and os.path.exists(APP_MIRROR), "php or the app is not available")
    def test_app_mirror_source_reads_usda_rows(self):
        script = r"""
        require $argv[1];
        $m = new Tellidar\Data\MirrorSource($argv[2], ['off', 'obf', 'usda']);
        $r = $m->fetch('016000275287');            // a 12-digit UPC-A scan
        $hide = new Tellidar\Data\MirrorSource($argv[2], ['off', 'obf']);
        echo json_encode([$r['status'], $r['source'], $r['barcode'], $r['product']['product_name'],
            $r['product']['nutriments']['salt_100g'], $hide->fetch('016000275287')['status'],
            count($m->search('cheerios')), $m->fetch('0012000161155')['source']]);
        """
        p = subprocess.run([PHP, "-r", script, APP_MIRROR, self.db], capture_output=True, text=True)
        self.assertEqual(0, p.returncode, p.stderr)
        self.assertEqual(["found", "usda", "0016000275287", "Cheerios Cereal", 1.2175, "not_found", 1, "off"], json.loads(p.stdout))


if __name__ == "__main__":
    unittest.main(verbosity=1)
