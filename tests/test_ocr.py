#!/usr/bin/env python3
"""
Tests of the auto-OCR pipeline (no internet needed):

  * extraction + quality gates on realistic OCR texts (cosmetics and food; EN/FR/DE/AR; multilingual
    packs; garbage and front-of-pack photos that must be rejected)
  * nutrition reading: same results as app/public/assets/js/label.js (run with node), plausibility gates
  * Google Cloud Vision JSON layouts as OFF/OBF publish them; Robotoff nutrient_extraction
  * candidate collection inside the weekly mirror build (both image layouts)
  * the runner end to end against a local fake of the S3 bucket, image servers and Robotoff:
    priority order, rate budget, resumability, pruning, published file
  * the Hostinger importer (import-ocr.php) and the app's PHP reader on the Python output

Run:  python3 tests/test_ocr.py
"""
from __future__ import annotations

import functools
import gzip
import http.server
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "build"))
sys.path.insert(0, os.path.join(ROOT, "ocr"))
sys.path.insert(0, HERE)

import auto_ocr  # noqa: E402
import build_mirror  # noqa: E402
import make_samples as ms  # noqa: E402
import ocr_candidates as oc  # noqa: E402
import ocr_extract as ox  # noqa: E402
from test_mirror import ReleaseHandler, php_export  # noqa: E402

PHP = shutil.which("php") or "php"
NODE = shutil.which("node")
APP = os.path.join(os.path.dirname(ROOT), "app")
SAMPLES = json.load(open(os.path.join(HERE, "ocr_samples", "samples.json"), encoding="utf-8"))
VOCAB = {k: set(ox.norm_words(v)) for k, v in SAMPLES["vocab"].items()}


def read_text(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


def write_text(path: str, text: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def gcv(text: str, lang: str | None = "en", created: int | None = 1700000000, with_responses: bool = True) -> dict:
    """A Google Cloud Vision response shaped like the files on images.open*facts.org (verified 2026-12-06)."""
    r = {"textAnnotations": [{"locale": lang or "", "description": text}],
         "fullTextAnnotation": {"text": text, "pages": [{"property": {"detectedLanguages": [{"languageCode": lang or "und", "confidence": 0.9}]}}]}}
    doc = {"responses": [r]} if with_responses else r
    if created is not None:
        doc["created_at"] = created
    return doc


class ExtractionTest(unittest.TestCase):
    def test_ingredient_samples(self):
        for s in SAMPLES["ingredients"]:
            with self.subTest(s["id"]):
                r = ox.extract_ingredients(ox.OcrText(s["text"]), s["kind"], VOCAB[s["kind"]], s["lang"])
                if s["expect"] == "reject":
                    self.assertFalse(r.ok, f"{s['id']} should be rejected, got {getattr(r, 'text', '')!r}")
                    continue
                self.assertTrue(r.ok, f"{s['id']}: {getattr(r, 'reason', '')} {r.metrics}")
                self.assertTrue(r.text.startswith(s["starts"]), r.text)
                self.assertTrue(r.text.endswith(s["ends"]), r.text)
                self.assertGreaterEqual(r.confidence, 0.8)
                if "out_lang" in s:
                    self.assertEqual(s["out_lang"], r.lang)

    def test_gates_need_the_vocabulary_for_unknown_words(self):
        s = next(x for x in SAMPLES["ingredients"] if x["id"] == "food_fr_spread")
        r = ox.extract_ingredients(ox.OcrText(s["text"]), "food", set(), "fr")
        self.assertFalse(r.ok, "without the mined vocabulary unknown words fail the gate (no guessing)")
        self.assertIn(r.reason, ("unknown_words", "unknown_items"))

    def test_gate_limits(self):
        sec = ox.Section("Aqua, Glycerin", "en", True, 0)
        self.assertEqual("too_short", ox.gate(sec, "beauty", set()).reason)
        sec = ox.Section("Aqua, Glycerin, " + "x" * 50 + ", Parfum, Limonene, Linalool", "en", True, 0)
        self.assertEqual("run_on_token", ox.gate(sec, "beauty", set()).reason)
        sec = ox.Section("Aqua 12, Glycerin 34, Parfum 56, Limonene 78, Linalool 90", "en", True, 0)
        self.assertEqual("too_many_digits", ox.gate(sec, "beauty", set()).reason)
        sec = ox.Section("Aqua, Glycerin, Parfum, Limonene, Linalool, Citral", "en", True, 0)
        self.assertLess(ox.gate(sec, "beauty", set(), engine="tesseract").confidence, ox.gate(sec, "beauty", set()).confidence)

    def test_split_items_like_cosmetickb(self):
        self.assertEqual(["Aqua", "Parfum", "CI 77891"], ox.split_items("Aqua, Parfum (Fragrance), CI 77891."))
        self.assertEqual(["دقيق", "سكر", "ملح"], ox.split_items("دقيق، سكر، ملح"))

    def test_gcv_layouts(self):
        o = ox.gcv_text(gcv("Ingredients: Aqua", "fr"))
        self.assertEqual(("Ingredients: Aqua", "fr", 1700000000), (o.text, o.lang, o.created_at))
        o = ox.gcv_text(gcv("Aqua", None, created=None, with_responses=True))  # OBF: responses only, no created_at
        self.assertEqual("Aqua", o.text)
        self.assertIsNone(o.created_at)
        self.assertIsNone(ox.gcv_text({"responses": [{"error": {"code": 3}}]}))
        self.assertIsNone(ox.gcv_text({"responses": [{}]}))
        self.assertIsNone(ox.gcv_text([1, 2]))
        old = {"responses": [{"textAnnotations": [{"locale": "de", "description": "Zutaten: Zucker"}]}]}
        self.assertEqual(("Zutaten: Zucker", "de"), (ox.gcv_text(old).text, ox.gcv_text(old).lang))

    def test_nutrition_samples(self):
        for s in SAMPLES["nutrition"]:
            with self.subTest(s["id"]):
                r = ox.extract_nutrition(s["text"])
                if s["expect"] == "reject":
                    self.assertFalse(r.ok)
                    self.assertTrue(r.reason.startswith(s["reason"]), r.reason)
                    continue
                self.assertTrue(r.ok, getattr(r, "reason", ""))
                self.assertEqual(s["basis"], r.basis)
                for k, v in s["values"].items():
                    self.assertAlmostEqual(v, r.values[k], places=3, msg=k)

    @unittest.skipUnless(NODE and os.path.exists(os.path.join(APP, "public", "assets", "js", "label.js")),
                         "node or app/public/assets/js/label.js not available (data repo alone)")
    def test_nutrition_parity_with_label_js(self):
        texts = {s["id"]: s["text"] for s in SAMPLES["nutrition"]}
        script = ("const L=require(%s);const s=JSON.parse(require('fs').readFileSync(0,'utf8'));const o={};"
                  "for(const k of Object.keys(s))o[k]=L.readNutrition(s[k]);process.stdout.write(JSON.stringify(o));"
                  % json.dumps(os.path.join(APP, "public", "assets", "js", "label.js")))
        p = subprocess.run([NODE, "-e", script], input=json.dumps(texts), capture_output=True, text=True, timeout=60)
        self.assertEqual(0, p.returncode, p.stderr)
        js = json.loads(p.stdout)
        for k, t in texts.items():
            py = ox.read_nutrition(t)
            self.assertEqual(js[k]["basis"], py["basis"], k)
            self.assertEqual(js[k]["needsServing"], py["needsServing"], k)
            self.assertEqual({a: round(b, 6) for a, b in js[k]["values"].items()}, {a: round(b, 6) for a, b in py["values"].items()}, k)

    def test_plausibility(self):
        ok = {"energy_kj": 1960, "energy_kcal": 467, "fat": 17, "saturated_fat": 8.2, "carbohydrates": 70, "sugars": 25, "proteins": 6.5, "salt": 0.6}
        self.assertEqual([], ox.check_nutrition(ok))
        self.assertIn("sat_gt_fat", ox.check_nutrition({**ok, "saturated_fat": 20}))
        self.assertIn("sugars_gt_carbs", ox.check_nutrition({**ok, "sugars": 80}))
        self.assertIn("kj_kcal_mismatch", ox.check_nutrition({**ok, "energy_kj": 467}))
        self.assertIn("missing_salt", ox.check_nutrition({k: v for k, v in ok.items() if k != "salt"}))
        self.assertIn("mass_over_100", ox.check_nutrition({**ok, "fat": 60, "carbohydrates": 60}))

    def test_robotoff_prediction(self):
        pred = {"type": "nutrient_extraction", "data": {"nutrients": {
            "energy-kcal_100g": {"value": "467", "unit": "kcal"}, "fat_100g": {"value": "17", "unit": "g"},
            "saturated-fat_100g": {"value": "8.2", "unit": "g"}, "carbohydrates_100g": {"value": "70", "unit": "g"},
            "sugars_100g": {"value": "25", "unit": "g"}, "proteins_100g": {"value": "6.5", "unit": "g"},
            "sodium_100g": {"value": "240", "unit": "mg"}, "salt_serving": {"value": "9", "unit": "g"}}}}
        r = ox.robotoff_nutrition(pred)
        self.assertTrue(r.ok, getattr(r, "reason", ""))
        self.assertAlmostEqual(0.6, r.values["salt"])
        as_list = {"data": {"nutrients": [{"entity": k, **v} for k, v in pred["data"]["nutrients"].items()]}}
        self.assertTrue(ox.robotoff_nutrition(as_list).ok)
        self.assertFalse(ox.robotoff_nutrition({"data": {}}).ok)


class CandidatesTest(unittest.TestCase):
    def test_image_refs_both_layouts(self):
        flat = {"images": {"1": {"uploaded_t": 10}, "2": {"uploaded_t": 30}, "3": {"uploaded_t": 20},
                           "ingredients_fr": {"imgid": "2", "rev": "7"}, "ingredients_en": {"imgid": "2", "rev": "8"},
                           "nutrition_fr": {"imgid": "3", "rev": "9"}, "front_fr": {"imgid": "1", "rev": "4"}}}
        ing, nut, up = oc.image_refs(flat, "fr")
        self.assertEqual([["2", "7", "ingredients_fr"]], ing)  # same raw image once
        self.assertEqual([["3", "9", "nutrition_fr"]], nut)
        self.assertEqual(["2", "3", "1"], up)
        nested = {"images": {"uploaded": {"4": {"uploaded_t": {"$numberLong": "5"}}, "6": {"uploaded_t": 9}},
                             "selected": {"ingredients": {"de": {"imgid": 4, "rev": 12}, "en": {"imgid": 6, "rev": 13}}}}}
        ing, nut, up = oc.image_refs(nested, "de")
        self.assertEqual([["4", "12", "ingredients_de"], ["6", "13", "ingredients_en"]], ing)
        self.assertEqual([], nut)
        self.assertEqual(["6", "4"], up)

    def test_collected_by_the_mirror_build(self):
        tmp = tempfile.mkdtemp(prefix="tellidar-ocr-cand-")
        try:
            exports = ms.make_exports(os.path.join(tmp, "s"))
            # One cosmetic without INCI but with photos, one food without nutrition, one without any photo.
            extra = os.path.join(tmp, "obf_extra.jsonl.gz")
            with gzip.open(exports["obf"], "rt", encoding="utf-8") as f:
                lines = f.read().splitlines()
            lines.append(json.dumps({"code": "4005900036650", "product_name": "Soft Creme", "brands": "Nivea", "lang": "de",
                                     "unique_scans_n": 12, "images": {"1": {"uploaded_t": 5}, "3": {"uploaded_t": 9},
                                                                      "ingredients_de": {"imgid": "3", "rev": "9"},
                                                                      "front_de": {"imgid": "1", "rev": "4"}}}))
            lines.append(json.dumps({"code": "4005900036667", "product_name": "No photo cream", "lang": "de"}))
            with gzip.open(extra, "wt", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            exports["obf"] = extra
            out = os.path.join(tmp, "out")
            args = ["--out-dir", out, "--chunk-size", "65536", "--workers", "1"]
            for s, p in exports.items():
                args += ["--source", f"{s}={p}"]
            self.assertEqual(0, build_mirror.main(args))
            with gzip.open(os.path.join(out, oc.CANDIDATES_NAME), "rt", encoding="utf-8") as fh:
                cands = [json.loads(l) for l in fh]
            by = {c["c"]: c for c in cands}
            self.assertIn("4005900036650", by)
            c = by["4005900036650"]
            self.assertEqual(("obf", "beauty", ["ingredients"], 12), (c["s"], c["k"], c["need"], c["scans"]))
            self.assertEqual(["3", "9", "ingredients_de"], c["ing"][0])
            self.assertEqual(["1", "", "uploaded"], c["ing"][1])
            self.assertNotIn("4005900036667", by, "no photo -> not a candidate")
            for c in cands:
                self.assertIn(c["s"], ("off", "obf", "opff"), "Open Products Facts has nothing Tellidar can score")
            vocab = oc.load_vocab(os.path.join(out, oc.VOCAB_NAME))
            self.assertIsInstance(vocab["food"], set)
            m = json.loads(read_text(os.path.join(out, "manifest.json")))
            self.assertEqual(oc.CANDIDATES_NAME, m["ocr"]["candidates_file"])
            self.assertGreaterEqual(m["ocr"]["stats"]["obf"]["candidates"], 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- fake OFF infrastructure

class FakeOff(http.server.SimpleHTTPRequestHandler):
    log: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        FakeOff.log.append((time.monotonic(), u.path, self.headers.get("User-Agent")))
        if u.path.startswith("/robotoff/predictions"):
            code = urllib.parse.parse_qs(u.query).get("barcode", [""])[0]
            f = os.path.join(self.directory, "robotoff", code + ".json")
            body = b'{"predictions": [], "count": 0}'
            if os.path.exists(f):
                with open(f, "rb") as fh:
                    body = fh.read()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        path = os.path.join(self.directory, u.path.lstrip("/"))
        if not os.path.isfile(path):
            self.send_error(404)
            return
        with open(path, "rb") as fh:
            body = fh.read()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def sample_text(sid: str) -> str:
    for group in ("ingredients", "nutrition"):
        for s in SAMPLES[group]:
            if s["id"] == sid:
                return s["text"]
    raise KeyError(sid)


class RunnerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="tellidar-ocr-run-")
        cls.www = os.path.join(cls.tmp, "www")
        sp = auto_ocr.split_path

        def put(rel: str, doc: dict | None = None, gz: bool = False, raw: bytes | None = None):
            p = os.path.join(cls.www, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            data = raw if raw is not None else json.dumps(doc, ensure_ascii=False).encode()
            with open(p, "wb") as f:
                f.write(gzip.compress(data) if gz else data)

        # A: OBF, selected ingredients photo readable
        put(f"obf/{sp('4005900036650')}/3.json", gcv(sample_text("beauty_en_nivea"), "de", created=None))
        # B: OBF, selected photo is a front photo; an unselected upload has the INCI list
        put(f"obf/{sp('3600000000001')}/2.json", gcv(sample_text("beauty_front_only"), "fr", created=None))
        put(f"obf/{sp('3600000000001')}/5.json", gcv(sample_text("beauty_fr_cream"), "fr", created=None))
        # C: OBF, no OCR file at all -> no_ocr (retried much later)
        # D: OFF food, ingredients + nutrition from the bucket
        put(f"s3/{sp('3017620422003')}/4.json.gz", gcv(sample_text("food_fr_spread"), "fr"), gz=True)
        put(f"s3/{sp('3017620422003')}/5.json.gz", gcv(sample_text("fr_pour_100g"), "fr"), gz=True)
        # E: OFF nutrition photo unreadable -> Robotoff nutrient_extraction
        put(f"s3/{sp('5000000000001')}/2.json.gz", gcv("NUTRITION blurry 12 3 g kj", "en"), gz=True)
        put("robotoff/5000000000001.json", {"count": 1, "predictions": [{"type": "nutrient_extraction", "source_image": "/500/000/000/0001/2.jpg",
            "data": {"nutrients": {"energy-kj_100g": {"value": "1500", "unit": "kj"}, "energy-kcal_100g": {"value": "357", "unit": "kcal"},
                                   "fat_100g": {"value": "3.5", "unit": "g"}, "saturated-fat_100g": {"value": "0.5", "unit": "g"},
                                   "carbohydrates_100g": {"value": "70", "unit": "g"}, "sugars_100g": {"value": "4", "unit": "g"},
                                   "proteins_100g": {"value": "11", "unit": "g"}, "salt_100g": {"value": "1.2", "unit": "g"}}}}]})
        # F: OFF, scanned by a Tellidar user (wanted); not in the bucket yet -> image server (rate-limited)
        put(f"off/{sp('0810253011988')}/1.json", gcv(sample_text("food_en_us"), "en"))
        # G: OFF, not in the bucket, not wanted -> retried after the next monthly sync
        cls.candidates = [
            {"c": "4005900036650", "s": "obf", "k": "beauty", "l": "de", "need": ["ingredients"], "scans": 3, "ing": [["3", "9", "ingredients_de"], ["1", "", "uploaded"]]},
            {"c": "3600000000001", "s": "obf", "k": "beauty", "l": "fr", "need": ["ingredients"], "scans": 0, "ing": [["2", "4", "ingredients_fr"], ["5", "", "uploaded"]]},
            {"c": "3600000000002", "s": "obf", "k": "beauty", "l": "en", "need": ["ingredients"], "scans": 0, "ing": [["1", "2", "ingredients_en"]]},
            {"c": "3017620422003", "s": "off", "k": "food", "l": "fr", "need": ["ingredients", "nutrition"], "scans": 900,
             "ing": [["4", "5", "ingredients_fr"]], "nut": [["5", "6", "nutrition_fr"]]},
            {"c": "5000000000001", "s": "off", "k": "food", "l": "en", "need": ["nutrition"], "scans": 5, "nut": [["2", "3", "nutrition_en"]]},
            {"c": "0810253011988", "s": "off", "k": "food", "l": "en", "need": ["ingredients"], "scans": 0, "ing": [["1", "", "uploaded"]]},
            {"c": "5000000000002", "s": "off", "k": "food", "l": "en", "need": ["ingredients"], "scans": 0, "ing": [["1", "", "uploaded"]]},
        ]
        cls.cand_path = os.path.join(cls.tmp, "cand.jsonl.gz")
        cls.write_candidates(cls.candidates)
        cls.vocab_path = os.path.join(cls.tmp, "vocab.json.gz")
        with gzip.open(cls.vocab_path, "wt", encoding="utf-8") as f:
            json.dump({"version": 1, "beauty": sorted(VOCAB["beauty"]), "food": sorted(VOCAB["food"])}, f)
        cls.wanted = os.path.join(cls.tmp, "wanted.txt")
        with open(cls.wanted, "w") as f:
            f.write("810253011988\n")  # UPC-A form of 0810253011988
        handler = functools.partial(FakeOff, directory=cls.www)
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.state = os.path.join(cls.tmp, "state", "auto-ocr-state.sqlite")

    @classmethod
    def write_candidates(cls, cands):
        with gzip.open(cls.cand_path, "wt", encoding="utf-8") as f:
            for c in cands:
                f.write(json.dumps(c) + "\n")

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        if not os.environ.get("KEEP_TMP"):
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def args(self, out: str, *extra: str) -> list[str]:
        return ["--candidates", self.cand_path, "--vocab", self.vocab_path, "--state", self.state, "--out-dir", out,
                "--wanted", self.wanted, "--budget-minutes", "2", "--host-rate", "600", "--no-tesseract", "--s3-workers", "3",
                "--build-id", os.path.basename(out),
                "--url", f"s3={self.base}/s3", "--url", f"off={self.base}/off", "--url", f"obf={self.base}/obf",
                "--url", f"robotoff={self.base}/robotoff", *extra]

    def published(self, out: str) -> dict:
        idx = json.loads(read_text(os.path.join(out, "auto-ocr-index.json")))
        db = os.path.join(self.tmp, "check.sqlite")
        with gzip.open(os.path.join(out, idx["file"]), "rb") as f, open(db, "wb") as g:
            shutil.copyfileobj(f, g)
        con = sqlite3.connect(db)
        con.row_factory = sqlite3.Row
        rows = {(r["barcode"], r["field"]): dict(r) for r in con.execute("SELECT * FROM auto_ocr")}
        meta = dict(con.execute("SELECT k, v FROM meta").fetchall())
        con.close()
        return {"index": idx, "rows": rows, "meta": meta, "db": db}

    def test_1_priority_order(self):
        import argparse
        ns = argparse.Namespace(candidates=self.cand_path, vocab=self.vocab_path, state=os.path.join(self.tmp, "order.sqlite"),
                                out_dir=os.path.join(self.tmp, "o0"), wanted=self.wanted, budget_minutes=1, host_rate=600,
                                s3_workers=1, no_robotoff=False, no_tesseract=True, tesseract_langs="eng", build_id="x",
                                asset_base_url="", url=[])
        r = auto_ocr.Runner(ns)
        tasks, current = r.load_tasks()
        order = [(t["c"], t["field"], t["tier"]) for t in tasks]
        self.assertEqual(("0810253011988", "ingredients", 0), order[0], "scanned by users first")
        self.assertEqual({1}, {t for c, f, t in order[1:4]}, "then cosmetics")
        self.assertEqual("4005900036650", order[1][0], "cosmetics by scans")
        self.assertEqual(("3017620422003", "ingredients", 2), order[4], "then food by unique_scans_n")
        self.assertEqual(8, len(current))
        r.db.close()

    def test_2_run_resume_prune_and_install(self):
        FakeOff.log.clear()
        out1 = os.path.join(self.tmp, "run1")
        self.assertEqual(0, auto_ocr.main(self.args(out1)))
        pub = self.published(out1)
        rows = pub["rows"]
        self.assertEqual({("4005900036650", "ingredients"), ("3600000000001", "ingredients"), ("3017620422003", "ingredients"),
                          ("3017620422003", "nutrition"), ("5000000000001", "nutrition"), ("0810253011988", "ingredients")}, set(rows))
        a = rows[("4005900036650", "ingredients")]
        self.assertTrue(a["text"].startswith("Aqua, Paraffinum Liquidum"))
        self.assertEqual(("beauty", "obf", "gcv", "ingredients_de", "3"), (a["kind"], a["source"], a["method"], a["image_key"], a["image_id"]))
        self.assertEqual("https://images.openbeautyfacts.org/images/products/400/590/003/6650/ingredients_de.9.400.jpg", a["image_url"],
                         "visitors are linked to the project's own image, never to the bucket")
        b = rows[("3600000000001", "ingredients")]
        self.assertEqual(("uploaded", "5"), (b["image_key"], b["image_id"]))
        self.assertTrue(b["image_url"].endswith("/360/000/000/0001/5.400.jpg"))
        n = json.loads(rows[("3017620422003", "nutrition")]["nutriments"])
        self.assertEqual(17, n["fat"])
        self.assertEqual("fr", rows[("3017620422003", "ingredients")]["lang"])
        e = rows[("5000000000001", "nutrition")]
        self.assertEqual("robotoff", e["method"])
        f = rows[("0810253011988", "ingredients")]
        self.assertTrue(f["image_url"].startswith("https://images.openfoodfacts.org/"))
        for r in rows.values():
            self.assertGreaterEqual(r["confidence"], 0.8)
        self.assertEqual(6, pub["index"]["rows"])
        self.assertEqual("tellidar-auto-ocr", pub["meta"]["kind"])
        # Every request carried the identifying User-Agent; the bucket was used for OFF, never the image server
        # except for the barcode users scanned.
        self.assertTrue(all(ua and ua.startswith("Tellidar-Mirror/") for _, _, ua in FakeOff.log))
        off_host = [p for _, p, _ in FakeOff.log if p.startswith("/off/")]
        self.assertEqual([f"/off/{auto_ocr.split_path('0810253011988')}/1.json"], off_host)
        run = json.loads(read_text(os.path.join(out1, "auto-ocr-run.json")))
        self.assertEqual(0, run["remaining"])

        # Resume: nothing new to do (final outcomes and future retry dates are remembered).
        FakeOff.log.clear()
        out2 = os.path.join(self.tmp, "run2")
        self.assertEqual(0, auto_ocr.main(self.args(out2)))
        self.assertEqual(0, json.loads(read_text(os.path.join(out2, "auto-ocr-run.json")))["tasks"])
        self.assertEqual([], FakeOff.log)
        self.assertEqual(6, self.published(out2)["index"]["rows"])

        # A product completed upstream leaves the candidate list -> its row is pruned.
        self.write_candidates([c for c in self.candidates if c["c"] != "4005900036650"])
        out3 = os.path.join(self.tmp, "run3")
        self.assertEqual(0, auto_ocr.main(self.args(out3)))
        pub3 = self.published(out3)
        self.assertEqual(5, pub3["index"]["rows"])
        self.assertEqual(1, json.loads(read_text(os.path.join(out3, "auto-ocr-run.json")))["pruned"])
        self.write_candidates(self.candidates)

        # The app's own PHP classes read the Python output and merge it into an open record.
        if os.path.isdir(os.path.join(APP, "src")):
            p = subprocess.run([PHP, os.path.join(HERE, "php", "auto_ocr_cli.php"), os.path.join(APP, "src"), pub3["db"],
                                "3017620422003", "off", json.dumps({"product_name": "Nutella", "lang": "fr"})],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(0, p.returncode, p.stderr + p.stdout)
            res = json.loads(p.stdout)
            self.assertEqual(["ingredients", "nutrition"], res["merged"])
            self.assertTrue(res["has_ingredients"] and res["has_nutrition"])
            self.assertEqual("fr", res["ingredients"]["lang"])

        # Hostinger importer: install, idempotent re-run, checksum failure.
        self.run_importer(out3, pub3)

    def run_importer(self, out: str, pub: dict):
        www = os.path.join(self.tmp, "rel")
        os.makedirs(www, exist_ok=True)
        for f in os.listdir(out):
            shutil.copy(os.path.join(out, f), www)
        handler = functools.partial(ReleaseHandler, directory=www)
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            idx = json.loads(read_text(os.path.join(www, "auto-ocr-index.json")))
            idx["asset_base_url"] = base + "/"
            write_text(os.path.join(www, "auto-ocr-index.json"), json.dumps(idx))
            storage = os.path.join(self.tmp, "hostinger", "storage")
            os.makedirs(storage, exist_ok=True)
            cfg_path = os.path.join(self.tmp, "import-config.php")
            cfg = {"ocr_index_url": base + "/auto-ocr-index.json", "ocr_db_path": os.path.join(storage, "auto_ocr.sqlite"),
                   "work_dir": os.path.join(storage, "mirror-work"), "allow_http": True, "time_budget": 60}
            write_text(cfg_path, "<?php return " + php_export(cfg) + ";\n")
            script = os.path.join(ROOT, "server", "import-ocr.php")
            p = subprocess.run([PHP, script, f"--config={cfg_path}"], capture_output=True, text=True, timeout=120)
            self.assertEqual(0, p.returncode, p.stdout + p.stderr)
            self.assertIn("installed auto-OCR build", p.stdout)
            con = sqlite3.connect(cfg["ocr_db_path"])
            self.assertEqual(pub["index"]["rows"], con.execute("SELECT COUNT(*) FROM auto_ocr").fetchone()[0])
            con.close()
            p = subprocess.run([PHP, script, f"--config={cfg_path}"], capture_output=True, text=True, timeout=120)
            self.assertIn("already installed", p.stdout)
            # A new build whose file does not match its checksum is refused (exit 4) and the live file is kept.
            idx["build_id"] = "tampered"
            idx["gz_sha256"] = "0" * 64
            write_text(os.path.join(www, "auto-ocr-index.json"), json.dumps(idx))
            p = subprocess.run([PHP, script, f"--config={cfg_path}"], capture_output=True, text=True, timeout=120)
            self.assertEqual(4, p.returncode, p.stdout + p.stderr)
            self.assertTrue(os.path.exists(cfg["ocr_db_path"]))
            # A malformed index is refused (exit 1).
            write_text(os.path.join(www, "auto-ocr-index.json"), '{"kind": "something-else"}')
            p = subprocess.run([PHP, script, f"--config={cfg_path}"], capture_output=True, text=True, timeout=120)
            self.assertEqual(1, p.returncode)
        finally:
            httpd.shutdown()

    def test_3_host_budget_is_respected(self):
        b = auto_ocr.Budget(per_min=120)  # one slot every 0.5 s
        t0 = time.monotonic()
        for _ in range(4):
            self.assertTrue(b.acquire(time.monotonic() + 60))
        self.assertGreaterEqual(time.monotonic() - t0, 1.4)
        self.assertFalse(auto_ocr.Budget(per_min=60).acquire(time.monotonic() - 1), "deadline already passed")
        late = auto_ocr.Budget(per_min=1)
        self.assertTrue(late.acquire(time.monotonic() + 1))
        self.assertFalse(late.acquire(time.monotonic() + 1), "no slot before the deadline -> refused, not slept through")
        self.assertFalse(auto_ocr.Budget(per_min=0).acquire(time.monotonic() + 60), "0 = never contact OFF-family servers")

    def test_5_robots_txt_is_honoured(self):
        robots = os.path.join(self.www, "robots.txt")
        write_text(robots, "User-agent: *\nDisallow: /api\n\nUser-agent: Tellidar-Mirror\nDisallow: /robotoff/\n")
        try:
            self.write_candidates([c for c in self.candidates if c["c"] == "5000000000001"])
            out = os.path.join(self.tmp, "run-robots")
            args = self.args(out)
            args[args.index("--state") + 1] = os.path.join(self.tmp, "state-robots.sqlite")
            self.assertEqual(0, auto_ocr.main(args))
            run = json.loads(read_text(os.path.join(out, "auto-ocr-run.json")))
            self.assertEqual(0, run["rows"], "Robotoff disallowed by robots.txt -> not asked")
            self.assertTrue(any(k.startswith("robots_blocked:") for k in run["stats"]), run["stats"])
        finally:
            os.remove(robots)
            self.write_candidates(self.candidates)

    def test_4_files_and_workflow(self):
        for f in ("server/import-ocr.php", "server/import-config.sample.php"):
            p = subprocess.run([PHP, "-l", os.path.join(ROOT, f)], capture_output=True, text=True)
            self.assertEqual(0, p.returncode, p.stdout)
        try:
            import yaml  # type: ignore
        except ImportError:
            self.skipTest("PyYAML not installed")
        path = os.path.join(ROOT, ".github", "workflows", "auto-ocr.yml")
        wf = yaml.safe_load(read_text(path))
        on = wf.get("on", wf.get(True))
        self.assertEqual(1, len(on["schedule"]))
        job = wf["jobs"]["ocr"]
        self.assertLessEqual(job["timeout-minutes"], 350, "inside GitHub's 6 h job limit")
        text = read_text(path)
        self.assertNotIn("secrets.", text, "no secrets needed")
        for needle in ("ocr/auto_ocr.py", "--prerelease --latest=false", "auto-ocr-index.json", "concurrency", "--host-rate",
                       "https://tellidar.com/data/ocr-wanted.txt"):
            self.assertIn(needle, text)
        mirror = read_text(os.path.join(ROOT, ".github", "workflows", "mirror.yml"))
        self.assertIn("ocr-candidates.jsonl.gz", mirror)


if __name__ == "__main__":
    unittest.main(verbosity=2)
