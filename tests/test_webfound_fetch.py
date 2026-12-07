"""Tests for build/webfound_fetch.py (offline: no network)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "build"))
import webfound_fetch as w  # noqa: E402


class FetchTest(unittest.TestCase):
    def test_twins(self):
        self.assertEqual(["016000435322", "0016000435322", "00016000435322"], w.twins("0016000435322"))
        self.assertEqual(["00052595"], w.twins("00052595"))

    def test_safe_url(self):
        self.assertTrue(w.safe_url("https://www.example.com/p/1"))
        for u in ("http://example.com/", "https://10.0.0.1/a", "https://localhost/x", "ftp://a.b/c", "https://a.local/x"):
            self.assertFalse(w.safe_url(u), u)

    def test_extract_only_facts(self):
        raw = open(os.path.join(HERE, "webfound_fetch_samples", "https_www_example_com_p_1.html")).read()
        s = w.summarize("https://www.example.com/p/1", raw, "0016000435322")
        self.assertTrue(s["mentions_barcode"])
        self.assertEqual("Crunchy Oat Bars", s["jsonld_product"]["name"])
        self.assertEqual("ExampleBrand", s["jsonld_product"]["brand"])
        self.assertEqual(["Whole Grain Oats, Sugar, Canola Oil, Rice Flour, Honey, Salt, Brown Sugar Syrup, Baking Soda, "
                          "Soy Lecithin, Natural Flavor."], s["ingredients_snippets"])
        self.assertEqual(["Calories 190", "Total Fat 7g", "Sodium 180mg", "Protein 3g"], s["nutrition_lines"])
        blob = json.dumps(s)
        self.assertNotIn("Great taste", blob)          # marketing text is not kept
        self.assertNotIn("var a", blob)

    def test_other_barcode_not_matched(self):
        raw = open(os.path.join(HERE, "webfound_fetch_samples", "https_www_example_com_p_1.html")).read()
        self.assertFalse(w.summarize("https://www.example.com/p/1", raw, "0016000435339")["mentions_barcode"])

    def test_one_ingredient_per_line(self):
        raw = open(os.path.join(HERE, "webfound_fetch_samples", "https_incidecoder_com_products_x.html")).read()
        s = w.summarize("https://incidecoder.com/products/x", raw, "0859581006532")
        self.assertEqual(["Aqua, Stearic Acid, Sorbitol, Myristic Acid, Glycerin, Lauric Acid, Parfum"], s["ingredients_snippets"])

    def test_list_stops_at_next_section(self):
        self.assertEqual(["Water, Sugar, Salt, Yeast."], w.ingredient_snippets("Ingredients: Water, Sugar, Salt, Yeast.\nAllergens: none\nNutrition"))
        self.assertEqual(["Water, Sugar, Salt, Yeast"], w.ingredient_snippets("INGREDIENTS\nWater, Sugar, Salt, Yeast\nContains: wheat"))

    def test_navigation_and_boilerplate_ignored(self):
        for txt in ("Ingredients\nBreakfast\nHoney & Syrup\nButter\nCheese\nCoffee\nView all\nDeals",
                    "Ingredients\nDecode INCI\nLogin\nRegister\nProducts",
                    "Ingredients: , allergen, or other product information displayed on our website, as it is provided by manufacturers."):
            self.assertEqual([], w.ingredient_snippets(txt), txt)

    def test_marketing_ingredients_line_ignored(self):
        self.assertEqual([], w.ingredient_snippets("Made with simple ingredients you love\nBuy now"))

    def test_cli_offline(self):
        d = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(d, "webfound"))
            with open(os.path.join(d, "webfound", "candidates.jsonl"), "w") as fh:
                fh.write(json.dumps({"barcode": "0016000435322", "urls": ["https://www.example.com/p/1", "http://x.example.com/"],
                                     "searched_at": "2026-12-06T21:00:00Z"}) + "\n")
                fh.write("not json\n")
                fh.write(json.dumps({"barcode": "12ab", "urls": []}) + "\n")
            subprocess.run([sys.executable, os.path.join(HERE, "..", "build", "webfound_fetch.py"), "--repo", d,
                            "--offline-html", os.path.join(HERE, "webfound_fetch_samples")], check=True, capture_output=True)
            files = os.listdir(os.path.join(d, "webfound", "snippets"))
            self.assertEqual(["0016000435322.json"], files)
            j = json.load(open(os.path.join(d, "webfound", "snippets", files[0])))
            self.assertEqual(1, len(j["pages"]))        # the http:// URL is dropped
        finally:
            shutil.rmtree(d)


class NamesTest(unittest.TestCase):
    def test_names(self):
        d = tempfile.mkdtemp()
        try:
            wf = os.path.join(d, "webfound")
            os.makedirs(wf)
            open(os.path.join(wf, "wanted.txt"), "w").write("0015000047757\nabc\n00052595\n")
            fake = lambda b: {"off": {"found": b == "0015000047757", "name": "Yogurt blends snack" if b == "0015000047757" else "",
                                      "brands": "Gerber" if b == "0015000047757" else "", "has_ingredients": False},
                              "obf": {"found": False, "name": "", "brands": "", "has_ingredients": False}}
            self.assertEqual(2, w.update_names(wf, 10, lookup=fake))
            n = json.load(open(os.path.join(wf, "names.json")))
            self.assertEqual(["00052595", "0015000047757"], list(n))
            self.assertEqual("Gerber", n["0015000047757"]["brand"])
            self.assertFalse(n["00052595"]["in_off"])
            self.assertEqual(0, w.update_names(wf, 10, lookup=fake))   # fresh entries are not re-checked
        finally:
            shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main()
