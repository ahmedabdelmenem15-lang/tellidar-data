#!/usr/bin/env python3
"""
Tests of server/import-webfound.php on tests/webfound_samples/records.jsonl, served by a local HTTP
server with ETag / 304 support. Uses the app's validators from ../app (the dev tree), as on Hostinger.

Run:  python3 tests/test_webfound.py      (needs php 8.x with pdo_sqlite, curl, mbstring)
"""
from __future__ import annotations

import functools
import hashlib
import http.server
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PHP = shutil.which("php")
IMPORTER = os.path.join(ROOT, "server", "import-webfound.php")
APP = os.path.join(os.path.dirname(ROOT), "app")
KB = os.path.join(os.path.dirname(ROOT), "data")
SAMPLES = os.path.join(HERE, "webfound_samples", "records.jsonl")


class EtagHandler(http.server.SimpleHTTPRequestHandler):
    hits: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        path = self.translate_path(self.path)
        if not os.path.isfile(path):
            self.send_error(404)
            return
        with open(path, "rb") as fh:
            data = fh.read()
        etag = '"' + hashlib.sha256(data).hexdigest()[:16] + '"'
        EtagHandler.hits.append((self.path, self.headers.get("If-None-Match")))
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("ETag", etag)
        self.end_headers()
        self.wfile.write(data)


@unittest.skipUnless(PHP and os.path.isdir(APP) and os.path.isdir(KB), "php or the app/knowledge base is not available")
class WebFoundImportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="tellidar-webfound-test-")
        cls.www = os.path.join(cls.tmp, "www", "webfound")
        os.makedirs(cls.www)
        shutil.copy(SAMPLES, os.path.join(cls.www, "records.jsonl"))
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(EtagHandler, directory=os.path.join(cls.tmp, "www")))
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}/webfound/records.jsonl"
        cls.storage = os.path.join(cls.tmp, "tellidar-app", "storage")
        os.makedirs(cls.storage)
        cls.db = os.path.join(cls.storage, "webfound.sqlite")
        cls.cfg = os.path.join(cls.tmp, "import-config.php")
        with open(cls.cfg, "w", encoding="utf-8") as f:
            f.write("<?php return " + json.dumps({
                "webfound_url": cls.url, "webfound_db_path": cls.db, "webfound_work_dir": os.path.join(cls.storage, "webfound-work"),
                "app_root": APP, "kb_dir": KB, "allow_http": True, "log_file": "",
            }).replace("{", "[").replace("}", "]").replace('":', '" =>') + ";\n")

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        if not os.environ.get("KEEP_TMP"):
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_import(self, *extra):
        return subprocess.run([PHP, IMPORTER, "--config=" + self.cfg, *extra], capture_output=True, text=True)

    def rows(self):
        con = sqlite3.connect(self.db)
        con.row_factory = sqlite3.Row
        out = {r["barcode"]: dict(r) for r in con.execute("SELECT * FROM webfound")}
        meta = {r["k"]: r["v"] for r in con.execute("SELECT k, v FROM meta")}
        con.close()
        return out, meta

    def test_1_import_validates_every_line_and_keeps_the_newest(self):
        p = self.run_import()
        self.assertEqual(0, p.returncode, p.stdout + p.stderr)
        rows, meta = self.rows()
        self.assertEqual({"0123456789012", "0038000138416", "0078000001235", "0099000012342"}, set(rows))
        self.assertEqual("tellidar-webfound", meta["kind"])
        rej = json.loads(meta["rejected"])
        self.assertEqual({"barcode": 1, "source_url": 2, "ingredients_gate": 1, "kind": 1, "json": 1}, rej)
        chips = rows["0123456789012"]
        self.assertEqual("high", chips["confidence"])                       # the newer line won
        self.assertNotIn("Ingredients:", chips["ingredients_text"])         # isolated by the label reader
        self.assertIn("E330", chips["additives"])                           # additive detector on the isolated text
        self.assertEqual(23, json.loads(chips["nutriments"])["fat"])
        self.assertEqual("crunchyco.example.com", chips["source_domain"])
        self.assertIsNone(rows["0038000138416"]["nutriments"])               # cosmetics: INCI only
        self.assertEqual("beauty", rows["0038000138416"]["kind"])
        cola = rows["0078000001235"]
        self.assertIsNone(cola["nutriments"])                                # saturated fat > fat: numbers dropped, list kept
        self.assertEqual("implausible", cola["nutrition_note"])
        bar = json.loads(rows["0099000012342"]["nutriments"])
        self.assertAlmostEqual(28.571, bar["sugars"], places=3)              # per serving (42 g) -> per 100 g

    def test_2_unchanged_file_is_not_downloaded_again(self):
        EtagHandler.hits.clear()
        before = os.stat(self.db).st_mtime_ns
        p = self.run_import()
        self.assertEqual(0, p.returncode, p.stdout + p.stderr)
        self.assertIn("not modified", p.stdout)
        self.assertTrue(EtagHandler.hits and EtagHandler.hits[-1][1])        # If-None-Match was sent
        self.assertEqual(before, os.stat(self.db).st_mtime_ns)

    def test_3_a_much_smaller_file_is_refused_unless_allowed(self):
        # Pretend 100 products are installed: a file with 4 valid ones is refused (broken/truncated).
        state = os.path.join(self.storage, "webfound-work", "state.json")
        with open(state, encoding="utf-8") as f:
            s = json.load(f)
        s["installed"]["rows"] = 100
        with open(state, "w", encoding="utf-8") as f:
            json.dump(s, f)
        p = self.run_import("--force")
        self.assertEqual(3, p.returncode, p.stdout)
        self.assertEqual(4, len(self.rows()[0]), "the live file is untouched")
        p = self.run_import("--force", "--allow-drop")
        self.assertEqual(0, p.returncode, p.stdout + p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.storage, "webfound-work", "next.sqlite")))


if __name__ == "__main__":
    unittest.main(verbosity=1)
