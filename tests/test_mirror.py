#!/usr/bin/env python3
"""
End-to-end tests of the Tellidar mirror pipeline on synthetic exports (no internet needed):

  build -> manifest -> split -> (guards) -> delta patch -> HTTP "release" -> import.php
  (resumable, checksum-verified, atomic swap) -> patches -> barcode lookup + FTS search in
  Arabic/English through the PHP MirrorSource class.

Run:  python3 tests/test_mirror.py        (or: python3 -m pytest tests -q)
Needs python3 and php (8.x, pdo_sqlite, curl, zlib, mbstring; intl optional).
"""
from __future__ import annotations

import functools
import gzip
import hashlib
import http.server
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "build"))
sys.path.insert(0, HERE)

import build_mirror  # noqa: E402
import delta  # noqa: E402
import make_samples as ms  # noqa: E402
import mirror_common as mc  # noqa: E402

PHP = shutil.which("php") or "php"
IMPORT_PHP = os.path.join(ROOT, "server", "import.php")
APP_SRC = os.path.join(os.path.dirname(ROOT), "app", "src")  # read-only use, for the parity check


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


# --------------------------------------------------------------------------- tiny release server

class ReleaseHandler(http.server.SimpleHTTPRequestHandler):
    """Static files with HTTP Range support (like GitHub's asset CDN) + fault injection."""
    tamper: dict = {}        # path -> number of times to serve corrupted bytes
    redirect_latest = True
    requests: list = []

    def log_message(self, *a):  # quiet
        pass

    def do_GET(self):
        ReleaseHandler.requests.append((self.path, self.headers.get("Range")))
        # GitHub: /releases/latest/download/x -> 302 -> /releases/download/<tag>/x
        if self.path.startswith("/releases/latest/download/"):
            tag = open(os.path.join(self.directory, "LATEST")).read().strip()
            self.send_response(302)
            self.send_header("Location", f"/releases/download/{tag}/" + self.path.rsplit("/", 1)[1])
            self.end_headers()
            return
        path = self.translate_path(self.path)
        if not os.path.isfile(path):
            self.send_error(404)
            return
        data = open(path, "rb").read()
        if ReleaseHandler.tamper.get(self.path, 0) > 0:
            ReleaseHandler.tamper[self.path] -= 1
            data = bytes([data[0]]) + bytes([data[1] ^ 0xFF]) + data[2:]
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            start = int(a)
            end = min(int(b) if b else len(data) - 1, len(data) - 1)
            body = data[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        else:
            body = data
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()
        self.wfile.write(body)


class MirrorPipelineTest(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="tellidar-mirror-test-")
        cls.samples = os.path.join(cls.tmp, "samples")
        cls.exports = ms.make_exports(cls.samples)
        cls.deltas = ms.make_deltas(cls.samples)
        cls.out = os.path.join(cls.tmp, "build1")
        cls.www = os.path.join(cls.tmp, "www")
        os.makedirs(cls.www)
        handler = functools.partial(ReleaseHandler, directory=cls.www)
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.server_dir = os.path.join(cls.tmp, "hostinger", "tellidar-app", "storage")
        os.makedirs(os.path.join(cls.server_dir, "logs"))
        cls.db_live = os.path.join(cls.server_dir, "off_mirror.sqlite")

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        if not os.environ.get("KEEP_TMP"):
            shutil.rmtree(cls.tmp, ignore_errors=True)

    # ------------------------------------------------------------------ helpers

    def build(self, out, exports=None, extra=()):
        exports = exports or self.exports
        args = ["--out-dir", out, "--chunk-size", "65536", "--keep-db", "--workers", "2"]
        for s, p in exports.items():
            args += ["--source", f"{s}={p}"]
        return build_mirror.main(args + list(extra))

    def publish(self, out_dir, files, index_path):
        """Lay out files like a GitHub release: /releases/download/<tag>/<asset>."""
        index = json.load(open(index_path))
        tag = index["release_tag"]
        rel = os.path.join(self.www, "releases", "download", tag)
        os.makedirs(rel, exist_ok=True)
        for f in files:
            shutil.copy(f, rel)
        shutil.copy(index_path, os.path.join(rel, "index.json"))
        with open(os.path.join(self.www, "LATEST"), "w") as f:
            f.write(tag)
        return tag

    def import_config(self, **over):
        cfg = {
            "index_url": f"{self.base}/releases/latest/download/index.json",
            "db_path": self.db_live,
            "work_dir": os.path.join(self.server_dir, "mirror-work"),
            "log_file": os.path.join(self.server_dir, "logs", "mirror-import.log"),
            "allow_http": True,
            "time_budget": 120,
            "batch_rows": 2000,
        }
        cfg.update(over)
        path = os.path.join(self.tmp, "import-config.php")
        with open(path, "w") as f:
            f.write("<?php return " + php_export(cfg) + ";\n")
        return path

    def run_import(self, cfg, *flags):
        p = subprocess.run([PHP, IMPORT_PHP, f"--config={cfg}", *flags], capture_output=True, text=True, timeout=120)
        return p.returncode, p.stdout + p.stderr

    def state(self):
        return json.load(open(os.path.join(self.server_dir, "mirror-work", "state.json")))

    def php_mirror(self, cmd, arg="", sources="off,obf"):
        p = subprocess.run([PHP, os.path.join(HERE, "php", "mirror_cli.php"), self.db_live, sources, cmd, arg],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        return json.loads(p.stdout)

    # ------------------------------------------------------------------ 1. build

    def test_01_build_manifest_split(self):
        rc = self.build(self.out, extra=["--asset-base-url", ""])
        self.assertEqual(rc, 0)
        m = json.load(open(os.path.join(self.out, "manifest.json")))
        rows = {s: v["rows"] for s, v in m["sources"].items()}
        self.assertEqual(rows, {"off": 408, "obf": 61, "opff": 31, "opf": 32})
        self.assertEqual(m["total_rows"], 532)
        off = m["sources"]["off"]
        self.assertEqual((off["lines"], off["bad_code"], off["empty"], off["invalid_json"]), (413, 2, 1, 1))
        self.assertEqual(off["export_sha256"], sha256(self.exports["off"]))
        self.assertEqual(off["max_last_modified"], ms.T0 - 20)
        # parts: several, each < 1.9 GiB, reassemble byte-identically
        self.assertGreater(len(m["parts"]), 1)
        db = os.path.join(self.out, build_mirror.DB_NAME)
        self.assertEqual(m["db"]["sha256"], sha256(db))
        joined = b""
        for p in m["parts"]:
            path = os.path.join(self.out, "parts", p["name"])
            self.assertLess(p["gz_size"], 1.9 * 1024 ** 3)
            self.assertEqual(p["gz_sha256"], sha256(path))
            raw = gzip.decompress(open(path, "rb").read())
            self.assertEqual(hashlib.sha256(raw).hexdigest(), p["raw_sha256"])
            self.assertEqual(len(joined), p["raw_offset"])
            joined += raw
        self.assertEqual(hashlib.sha256(joined).hexdigest(), m["db"]["sha256"])
        idx = json.load(open(os.path.join(self.out, "index.json")))
        self.assertEqual(idx["build_id"], m["build_id"])
        self.assertEqual(idx["patches"], [])

    def test_02_row_content(self):
        con = sqlite3.connect(os.path.join(self.out, build_mirror.DB_NAME))
        con.row_factory = sqlite3.Row
        get = lambda c: con.execute("SELECT * FROM off_products WHERE barcode=?", (c,)).fetchone()
        # 1002 images + 1003 nutrition + 1004 labels
        n = get("3017620422003")
        self.assertIsInstance(n["payload"], bytes)  # zlib-compressed by default
        p = mc.decode_payload(n["payload"])
        self.assertEqual(p["image_front_url"], "https://images.openfoodfacts.org/images/products/301/762/042/2003/front_fr.180.400.jpg")
        self.assertNotIn("image_front_small_url", p)  # rebuilt by MirrorSource::decodePayload
        self.assertIsNone(n["image_url"])
        self.assertEqual(p["nutriments"]["sugars_100g"], 56.3)
        self.assertNotIn("fiber_100g", p["nutriments"])  # source=estimate is dropped like OFF's downgrade
        self.assertEqual(p["labels"], "no palm oil free, green dot")
        self.assertEqual((n["has_ingredients"], n["has_nutrition"], n["has_image"]), (1, 1, 1))
        self.assertEqual(n["main_category"], "en:hazelnut-spreads")
        # per-serving 1003 nutrition -> per 100 g derived; sodium-only still counts as salt
        pep = mc.decode_payload(get("0012000161155")["payload"])
        self.assertAlmostEqual(pep["nutriments"]["sugars_100g"], 41 * 100 / 355, places=4)
        self.assertEqual(pep["nutrition_data_per"], "serving")
        self.assertEqual(pep["last_modified_t"], ms.T0 - 300)  # {"$numberLong"} unwrapped
        # old schema
        milk = get("6221007012345")
        mp = mc.decode_payload(milk["payload"])
        self.assertNotIn("nova-group_100g", mp["nutriments"])  # not read by the app -> dropped
        self.assertNotIn("fruits-vegetables-nuts-estimate-from-ingredients_100g", mp["nutriments"])
        self.assertNotIn("big_unused_field", mp)
        self.assertNotIn("states_tags", mp)
        self.assertIn("حليب", milk["fts_names"].split())     # article-less variant indexed
        self.assertIn("المراعي", milk["fts_names"].split())  # alef maksura normalised
        # hostile values
        evil = get("5000000000099")
        ep = mc.decode_payload(evil["payload"])
        self.assertEqual(evil["has_image"], 0)
        self.assertNotIn("image_front_url", ep)
        self.assertNotIn("sugars_100g", ep.get("nutriments", {}))
        self.assertNotIn("fat_100g", ep.get("nutriments", {}))
        self.assertEqual(ep["categories_tags"], ["en:x"])
        # dedupe across sources: newer wins
        self.assertEqual(get("5000000000010")["source"], "off")
        self.assertEqual(get("5000000000011")["source"], "opf")
        self.assertIsNone(get("4000000000001"))  # empty record dropped
        self.assertEqual(get("4000000000002")["has_image"], 1)
        self.assertEqual(mc.decode_payload(get("3600523614457")["payload"])["product_type"], "beauty")
        self.assertEqual(mc.decode_payload(get("3182550702409")["payload"])["product_type"], "petfood")
        self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        self.assertEqual(con.execute("SELECT v FROM mirror_meta WHERE k='build_id'").fetchone()[0],
                         json.load(open(os.path.join(self.out, "manifest.json")))["build_id"])

    def test_02b_popularity_and_display_nutrients(self):
        doc = {"code": "3017624010701", "product_name": "Nutella", "unique_scans_n": {"$numberInt": "46"},
               "popularity_tags": ["top-50-us-scans-2019", "top-50000-us-scans-2025", "top-100000-us-scans-2026",
                                   "top-1000-gb-scans-2026", "top-5000-gb-scans-2026", "top-10000-scans-2026",
                                   "top-75-percent-scans-2026", "at-least-5-gb-scans-2026", "top-country-gb-scans-2026",
                                   "top-100-si-scans-2026", 7, None],
               "nutriments": {"cholesterol_100g": 0.01, "vitamin-d_100g": 0.0000025, "biotin_100g": 1, "fat_100g": 30.9}}
        t2026 = 1797900000  # 2026-12-22
        row, why = mc.normalize_product(doc, "off", t2026)
        self.assertEqual(why, "ok")
        p = json.loads(row["payload"])
        self.assertEqual(p["unique_scans_n"], 46)
        self.assertEqual(p["pop"], {"gb": 1000, "us": 50000, "w": 10000})  # best tier of the last two years only
        self.assertEqual(p["nutriments"], {"cholesterol_100g": 0.01, "vitamin-d_100g": 0.0000025, "fat_100g": 30.9})
        for bad in ({}, {"unique_scans_n": 0, "popularity_tags": "x"}, {"unique_scans_n": "nan", "popularity_tags": ["top-10-scans-2024"]}):
            self.assertEqual(mc.popularity(bad, 2026), {})

    def test_03_parity_with_app_product_class(self):
        if not os.path.isdir(APP_SRC):
            self.skipTest("app/src not present")
        p = subprocess.run([PHP, os.path.join(HERE, "php", "product_parity.php"), APP_SRC,
                            os.path.join(self.out, build_mirror.DB_NAME)], capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        res = json.loads(p.stdout)
        self.assertEqual(res["checked"], 532)
        self.assertEqual(res["mismatches"], [])

    def test_04_normalizer_parity_python_php(self):
        samples = ["الْحَلِيبُ", "المراعى", "شوكولاتة", "أرز إسباني آمن ٱلله", "ﻻ ﷲ", "مُؤسسة رئيس", "ـــحليبـــ",
                   "٠١٢٣٤٥٦٧٨٩ ۰۱۲", "Nutélla CRÈME brûlée", "Straße", "İstanbul", "ÆØÅ æøå", "  a--b__c  ",
                   "café-crème 50%", "کیک فارسی", "日本の牛乳", "Ελληνικά", "", "x", "‏‎عصير‌ مانجو",
                   "e330, E-150d", "ʻokina", "naïve façade", "Ⅻ ①", "ＦＵＬＬ　ＷＩＤＴＨ"]
        p = subprocess.run([PHP, os.path.join(HERE, "php", "normalize.php")], input=json.dumps(samples),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        php = json.loads(p.stdout)
        for s, (pn, pq) in zip(samples, php):
            self.assertEqual(mc.normalize_text(s), pn, f"normalize {s!r}")
            self.assertEqual(mc.fts_query(s), pq, f"fts_query {s!r}")

    # ------------------------------------------------------------------ 2. guards

    def test_05_guard_refuses_truncated_export(self):
        small = ms.make_exports(os.path.join(self.tmp, "small"), off_limit=200)
        out = os.path.join(self.tmp, "build-small")
        rc = self.build(out, small, ["--previous-manifest", os.path.join(self.out, "manifest.json")])
        self.assertEqual(rc, 3)
        self.assertTrue(os.path.exists(os.path.join(out, "guard-failed.json")))
        self.assertFalse(os.path.exists(os.path.join(out, "manifest.json")))
        self.assertFalse(os.path.isdir(os.path.join(out, "parts")))
        rc = self.build(out, small, ["--previous-manifest", os.path.join(self.out, "manifest.json"), "--allow-drop"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.load(open(os.path.join(out, "manifest.json")))["guard"]["overridden"])

    def test_06_guard_min_rows_and_broken_gzip(self):
        out = os.path.join(self.tmp, "build-floor")
        self.assertEqual(self.build(out, extra=["--min-rows", "off=100000"]), 3)
        broken = dict(self.exports)
        cut = os.path.join(self.tmp, "cut-off.jsonl.gz")
        data = open(self.exports["off"], "rb").read()
        open(cut, "wb").write(data[: len(data) // 2])
        broken["off"] = cut
        self.assertEqual(self.build(os.path.join(self.tmp, "build-broken"), broken), 2)

    # ------------------------------------------------------------------ 3. delta

    def test_07_delta_patch(self):
        out = os.path.join(self.tmp, "delta1")
        args = ["--index", os.path.join(self.out, "index.json"), "--out-dir", out,
                "--source", f"off={self.deltas['off']}", "--source", f"obf={self.deltas['obf']}"]
        self.assertEqual(delta.main(args), 0)
        idx = json.load(open(os.path.join(out, "index.json")))
        self.assertEqual(len(idx["patches"]), 1)
        p = idx["patches"][0]
        self.assertEqual(p["seq"], 1)
        self.assertEqual(p["rows"], 3)
        self.assertEqual(p["rows_per_source"], {"off": 2, "obf": 1})
        self.assertEqual(p["to_watermarks"]["off"], ms.T0 + 80000)
        self.assertEqual(sha256(os.path.join(out, p["name"])), p["sha256"])
        rows = [json.loads(l) for l in gzip.open(os.path.join(out, p["name"]), "rt", encoding="utf-8")]
        by = {r["barcode"]: r for r in rows}
        self.assertNotIn("OLD VERSION", json.dumps(rows, ensure_ascii=False))
        self.assertEqual(by["6224000999999"]["product_name_ar"], "عصير مانجو طبيعي")  # newest of two versions
        self.assertEqual(by["3017620422003"]["off_last_modified"], ms.T0 + 10000)  # $numberLong unwrapped
        self.assertEqual(sorted(by["3017620422003"].keys()), sorted(mc.ROW_COLUMNS))
        type(self).delta1 = out
        # Running again with the same deltas: nothing new -> no patch.
        out2 = os.path.join(self.tmp, "delta1b")
        self.assertEqual(delta.main(["--index", os.path.join(out, "index.json"), "--out-dir", out2,
                                     "--source", f"off={self.deltas['off']}", "--source", f"obf={self.deltas['obf']}"]), 0)
        self.assertFalse(os.path.exists(os.path.join(out2, "index.json")))

    def test_08_delta_gap_needs_full_rebuild(self):
        d = os.path.join(self.tmp, "gap", "delta-off")
        os.makedirs(d)
        name = f"openfoodfacts_products_{ms.T0 + 500000}_{ms.T0 + 600000}.json.gz"
        ms.write_jsonl_gz(os.path.join(d, name), [{"code": "6224000999998", "product_name": "x", "last_modified_t": ms.T0 + 550000}])
        open(os.path.join(d, "index.txt"), "w").write(name + "\n")
        rc = delta.main(["--index", os.path.join(self.out, "index.json"), "--out-dir", os.path.join(self.tmp, "gap-out"),
                         "--source", f"off={d}"])
        self.assertEqual(rc, 4)

    # ------------------------------------------------------------------ 4. import on "Hostinger"

    def test_10_import_full_resumable(self):
        m = json.load(open(os.path.join(self.out, "manifest.json")))
        parts = [os.path.join(self.out, "parts", p["name"]) for p in m["parts"]]
        tag = self.publish(self.out, parts + [os.path.join(self.out, "manifest.json")], os.path.join(self.out, "index.json"))
        # Corrupt the 2nd part on its first download: the importer must discard and re-download it.
        ReleaseHandler.tamper[f"/releases/download/{tag}/{m['parts'][1]['name']}"] = 1
        cfg = self.import_config(one_part_per_run=True, max_download_bytes_per_run=4000)
        runs = 0
        while runs < 300:
            rc, out = self.run_import(cfg)
            self.assertEqual(rc, 0, out)
            runs += 1
            if self.state().get("installed"):
                break
        st = self.state()
        self.assertEqual(st["installed"]["build_id"], m["build_id"])
        self.assertGreater(runs, len(m["parts"]))  # really resumed across runs
        self.assertEqual(sha256(self.db_live), m["db"]["sha256"])  # byte-identical to the build
        log = open(os.path.join(self.server_dir, "logs", "mirror-import.log")).read()
        self.assertIn("sha256 mismatch", log)
        self.assertIn("is live", log)
        self.assertTrue(any(r for _, r in ReleaseHandler.requests if r and not r.startswith("bytes=0-")))  # Range resumes
        self.assertFalse(any(f.endswith(".gz") for f in os.listdir(os.path.join(self.server_dir, "mirror-work", "full"))))
        rc, out = self.run_import(cfg, "--status")
        self.assertEqual(json.loads(out)["installed"]["total_rows"], 532)

    def test_11_query_barcode_and_search(self):
        f = self.php_mirror("fetch", "6221007012345")
        self.assertEqual(f["status"], "found")
        self.assertEqual(f["product"]["brands"], "المراعي")
        self.assertEqual(f["product"]["image_front_small_url"],
                         "https://images.openfoodfacts.org/images/products/622/100/701/2345/front_ar.5.200.jpg")
        upc = self.php_mirror("fetch", "012000161155")  # 12-digit UPC -> stored as 13 digits
        self.assertEqual((upc["status"], upc["barcode"]), ("found", "0012000161155"))
        self.assertEqual(self.php_mirror("fetch", "3600523614457")["source"], "obf")
        self.assertEqual(self.php_mirror("fetch", "3182550702409")["status"], "not_found")  # opff not enabled
        self.assertEqual(self.php_mirror("fetch", "3182550702409", sources="off,obf,opff")["source"], "opff")
        self.assertEqual(self.php_mirror("fetch", "9999999999999")["status"], "not_found")

        def codes(q, **kw):
            return [r["barcode"] for r in self.php_mirror("search", q, **kw)]
        self.assertIn("6221007012345", codes("حليب"))            # article-less form matches الحليب
        self.assertIn("6221007012345", codes("الحَلِيب المراعي"))  # harakat in query, ي vs stored ى
        self.assertIn("6221007012345", codes("المراعى"))
        self.assertIn("6281006412345", codes("شوكولاته"))         # ه vs ة
        self.assertIn("6281006412345", codes("شوكو"))             # prefix
        self.assertIn("6223000123456", codes("ارز"))              # ا vs أ
        self.assertIn("6223000123456", codes("أرز 5"))            # Arabic-Indic digit stored as 5
        self.assertIn("3017620422003", codes("NUTÉLLA"))          # case + accent
        self.assertIn("3017620422003", codes("ferrero nut"))
        self.assertIn("6221007012345", codes("almarai milk"))
        self.assertIn("3600523614457", codes("كريم مرطب"))        # OBF, shadda in stored name
        self.assertEqual(codes("zzzzqqq"), [])
        self.assertEqual(codes('"; DROP TABLE off_products; --'), [])
        self.assertNotIn("3182550702409", codes("croquettes"))
        self.assertIn("3182550702409", codes("croquettes", sources="off,obf,opff"))
        brand = codes("جهينه")
        self.assertTrue(brand and all(c.startswith("7") for c in brand))  # fillers with brand جهينة
        info = self.php_mirror("info")
        self.assertEqual(info["applied_seq"], "0")

    def test_12_patches_resumable(self):
        idx = os.path.join(self.delta1, "index.json")
        p1 = json.load(open(idx))["patches"][0]
        self.publish(self.delta1, [os.path.join(self.delta1, p1["name"])], idx)
        cfg = self.import_config(batch_rows=1, max_batches_per_run=1)
        runs = 0
        while runs < 20:
            rc, out = self.run_import(cfg)
            self.assertEqual(rc, 0, out)
            runs += 1
            if self.state()["installed"]["applied_seq"] == 1:
                break
        self.assertEqual(self.state()["installed"]["applied_seq"], 1)
        self.assertGreaterEqual(runs, 3)
        self.assertEqual(self.php_mirror("fetch", "3017620422003")["product"]["product_name"], "Nutella Pâte à tartiner")
        self.assertIn("6224000999999", [r["barcode"] for r in self.php_mirror("search", "مانجو")])
        self.assertIn("3017620422003", [r["barcode"] for r in self.php_mirror("search", "nutella pate")])
        self.assertEqual(self.php_mirror("info")["applied_seq"], "1")

        # Day 2: one more delta file upstream -> patch 2 (milk renamed). FTS must forget the old words.
        d2 = ms.make_deltas(os.path.join(self.tmp, "day2"), with_day2=True)
        out = os.path.join(self.tmp, "delta2")
        self.assertEqual(delta.main(["--index", idx, "--out-dir", out, "--source", f"off={d2['off']}",
                                     "--source", f"obf={d2['obf']}"]), 0)
        idx2 = os.path.join(out, "index.json")
        p2 = json.load(open(idx2))["patches"][1]
        self.assertEqual(p2["seq"], 2)
        self.publish(out, [os.path.join(out, p2["name"])], idx2)
        rc, log = self.run_import(self.import_config())
        self.assertEqual(rc, 0, log)
        self.assertEqual(self.state()["installed"]["applied_seq"], 2)
        self.assertNotIn("6221007012345", [r["barcode"] for r in self.php_mirror("search", "دسم")])
        self.assertIn("6221007012345", [r["barcode"] for r in self.php_mirror("search", "الجديد")])
        con = sqlite3.connect(self.db_live)
        # patched rows are stored like the full build's (zlib BLOB), and decode to the patch content
        typ, payload = con.execute("SELECT typeof(payload), payload FROM off_products WHERE barcode='6224000999999'").fetchone()
        self.assertEqual(typ, "blob")
        self.assertEqual(mc.decode_payload(payload)["product_name_ar"], "عصير مانجو طبيعي")
        con.execute("INSERT INTO off_products_fts(off_products_fts) VALUES ('integrity-check')")  # raises if broken
        self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        con.close()
        type(self).index_after_patches = idx2

    def test_13_new_build_guard_and_atomic_swap(self):
        # A much smaller new build (truncated upstream) is refused by the server too.
        small = ms.make_exports(os.path.join(self.tmp, "small2"), off_limit=150)
        out = os.path.join(self.tmp, "build-small2")
        self.assertEqual(self.build(out, small, ["--build-id", "20991231-0000"]), 0)  # no previous -> CI guard off
        m2 = json.load(open(os.path.join(out, "manifest.json")))
        self.publish(out, [os.path.join(out, "parts", p["name"]) for p in m2["parts"]], os.path.join(out, "index.json"))
        before = sha256(self.db_live)
        rc, log = self.run_import(self.import_config())
        self.assertEqual(rc, 3, log)
        self.assertIn("refused", log)
        self.assertEqual(sha256(self.db_live), before)

        # A normal new build replaces the file atomically; an open reader keeps its snapshot.
        out3 = os.path.join(self.tmp, "build3")
        self.assertEqual(self.build(out3, extra=["--build-id", "20991231-0100"]), 0)
        m3 = json.load(open(os.path.join(out3, "manifest.json")))
        self.publish(out3, [os.path.join(out3, "parts", p["name"]) for p in m3["parts"]], os.path.join(out3, "index.json"))
        reader = sqlite3.connect(f"file:{self.db_live}?mode=ro", uri=True)
        reader.execute("BEGIN")
        old_seq = reader.execute("SELECT v FROM mirror_meta WHERE k='applied_seq'").fetchone()[0]
        rc, log = self.run_import(self.import_config())
        self.assertEqual(rc, 0, log)
        self.assertEqual(reader.execute("SELECT v FROM mirror_meta WHERE k='applied_seq'").fetchone()[0], old_seq)
        reader.close()
        st = self.state()["installed"]
        self.assertEqual((st["build_id"], st["applied_seq"]), ("20991231-0100", 0))
        self.assertEqual(sha256(self.db_live), m3["db"]["sha256"])
        self.assertEqual(self.php_mirror("fetch", "3017620422003")["product"]["product_name"], "Nutella")
        self.assertFalse(os.path.exists(self.db_live + "-journal"))

    def test_14_import_rejects_bad_index_and_http(self):
        cfg = self.import_config(allow_http=False)
        rc, log = self.run_import(cfg)
        self.assertEqual(rc, 1)
        self.assertIn("non-HTTPS", log)
        bad = os.path.join(self.www, "releases", "download", "bad")
        os.makedirs(bad, exist_ok=True)
        open(os.path.join(bad, "index.json"), "w").write('{"format": 1, "build_id": "../../x", "manifest": {"build_id": "../../x"}}')
        open(os.path.join(self.www, "LATEST"), "w").write("bad")
        rc, log = self.run_import(self.import_config())
        self.assertEqual(rc, 1)
        self.assertIn("invalid build id", log)

    # ------------------------------------------------------------------ 5. static checks

    def test_20_php_lint_and_workflow(self):
        for f in [IMPORT_PHP, os.path.join(ROOT, "server", "import-config.sample.php"),
                  os.path.join(ROOT, "integration", "MirrorSource.php")]:
            p = subprocess.run([PHP, "-l", f], capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        try:
            import yaml  # type: ignore
        except ImportError:
            self.skipTest("PyYAML not installed")
        wf = yaml.safe_load(open(os.path.join(ROOT, ".github", "workflows", "mirror.yml")))
        self.assertEqual(set(wf["jobs"]), {"full", "delta"})
        on = wf.get("on", wf.get(True))
        crons = [c["cron"] for c in on["schedule"]]
        self.assertEqual(len(crons), 2)
        text = open(os.path.join(ROOT, ".github", "workflows", "mirror.yml")).read()
        for needle in ("build/build_mirror.py", "build/delta.py", "--previous-manifest", "ATTRIBUTION.md", "index.json"):
            self.assertIn(needle, text)
        for f in ("ATTRIBUTION.md", "README.md", "INTEGRATION.md", os.path.join("server", "README.md")):
            self.assertTrue(os.path.exists(os.path.join(ROOT, f)), f)
        # The app patch must carry exactly the tested integration/MirrorSource.php.
        patch = open(os.path.join(ROOT, "integration", "app-integration.patch"), encoding="utf-8").read()
        block = patch.split("+++ b/app/src/Data/MirrorSource.php", 1)[1].split("\ndiff ", 1)[0]
        added = "\n".join(l[1:] for l in block.splitlines()[2:] if l.startswith("+"))
        self.assertEqual(added.strip(), open(os.path.join(ROOT, "integration", "MirrorSource.php"), encoding="utf-8").read().strip())


def php_export(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return "'" + v.replace("\\", "\\\\").replace("'", "\\'") + "'"
    if isinstance(v, dict):
        return "[" + ", ".join(f"{php_export(k)} => {php_export(x)}" for k, x in v.items()) + "]"
    raise TypeError(v)


if __name__ == "__main__":
    unittest.main(verbosity=2)
