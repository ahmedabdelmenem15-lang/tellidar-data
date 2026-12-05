#!/usr/bin/env python3
"""
Auto-OCR run: turns open pack photos of Open Food Facts family products that lack an ingredient
list (cosmetics, food) or a nutrition table (food) into "read automatically, not checked by a
person" data for Tellidar. Incremental and resumable: every run continues where the last stopped.

    python ocr/auto_ocr.py --candidates in/ocr-candidates.jsonl.gz --vocab in/ocr-vocab.json.gz \
        --state state/auto-ocr-state.sqlite --out-dir out [--wanted in/wanted.txt] \
        [--budget-minutes 300] [--host-rate 15] [--s3-workers 8] [--no-robotoff] [--no-tesseract]

Where the text comes from (docs/AUTO_OCR.md has the sources):
  * Open Food Facts products: the Google Cloud Vision OCR JSON that OFF publishes next to every image
    in its AWS open-data bucket (s3://openfoodfacts-images/data/<split code>/<imgid>.json.gz). OFF's
    docs recommend that bucket for bulk image access ("faster and allows concurrent download"). If the
    bucket has the image but no OCR file, Tesseract reads the bucket's image (optional).
  * Open Beauty Facts / Open Pet Food Facts: no bucket exists, so the same OCR JSON is read from the
    project's image server (images.<project>.org/images/products/<split code>/<imgid>.json), one
    request at a time and never faster than --host-rate per minute in total (default 15/min, the
    strictest limit OFF publishes for its API). Tesseract on those servers' photos is only used for
    barcodes real Tellidar users scanned (--wanted).
  * Robotoff nutrient_extraction predictions (OFF's own model) for OFF food whose table could not be
    read from the OCR text, through the same --host-rate budget.

Order: barcodes Tellidar users scanned that came back incomplete (--wanted), then cosmetics, then
food by unique_scans_n, then the rest. No cap other than the time budget.

Output (out/): tellidar-auto-ocr-<build>.sqlite.gz + auto-ocr-index.json (what the Hostinger
importer installs), auto-ocr-state.sqlite.gz (resume state for the next run), auto-ocr-run.json.

Exit codes: 0 ok, 2 input error.
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import heapq
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ocr_extract as ox  # noqa: E402
from ocr_candidates import load_vocab  # noqa: E402

USER_AGENT = os.environ.get("MIRROR_USER_AGENT", "Tellidar-Mirror/1.0 (contact@tellidar.com)")
DEFAULT_URLS = {
    "s3": "https://openfoodfacts-images.s3.eu-west-3.amazonaws.com/data",
    "off": "https://images.openfoodfacts.org/images/products",
    "obf": "https://images.openbeautyfacts.org/images/products",
    "opff": "https://images.openpetfoodfacts.org/images/products",
    "robotoff": "https://robotoff.openfoodfacts.org/api/v1",
}
SOURCE_NAMES = {"off": "Open Food Facts", "obf": "Open Beauty Facts", "opff": "Open Pet Food Facts"}
RETRY_NO_OCR_S3 = 35 * 86400     # the bucket syncs monthly
RETRY_NO_OCR_HOST = 120 * 86400
RETRY_NETWORK = 6 * 3600
TESS_LANGS = "eng+fra+deu+spa+ita+nld+ara"
STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS auto_ocr (
    barcode TEXT NOT NULL, field TEXT NOT NULL, source TEXT NOT NULL, kind TEXT NOT NULL,
    lang TEXT, text TEXT, nutriments TEXT, basis TEXT, serving_qty REAL,
    confidence REAL NOT NULL, method TEXT NOT NULL,
    image_key TEXT, image_id TEXT, image_rev TEXT, image_url TEXT,
    ocr_created_at INTEGER, extracted_at INTEGER NOT NULL, extractor_version INTEGER NOT NULL,
    PRIMARY KEY (barcode, field)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS attempts (
    barcode TEXT NOT NULL, field TEXT NOT NULL, image_id TEXT NOT NULL, outcome TEXT NOT NULL,
    detail TEXT, tried_at INTEGER NOT NULL, retry_after INTEGER, extractor_version INTEGER NOT NULL,
    PRIMARY KEY (barcode, field, image_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""
PUBLISHED_COLUMNS = ["barcode", "field", "source", "kind", "lang", "text", "nutriments", "basis", "serving_qty",
                     "confidence", "method", "image_key", "image_id", "image_rev", "image_url", "ocr_created_at",
                     "extracted_at", "extractor_version"]


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, file=sys.stderr, flush=True)


def split_path(code: str) -> str:
    """Image folder (OFF how-to-download-images): pad to 13 digits, then 3/3/3/rest."""
    c = code.zfill(13) if len(code) < 13 else code
    m = re.match(r"^(...)(...)(...)(.*)$", c)
    return "/".join(m.groups()) if m else c


# --------------------------------------------------------------------------- HTTP


class Budget:
    """At most `per_min` requests per minute in total, across threads (OFF infrastructure hosts)."""

    def __init__(self, per_min: float):
        self.disabled = per_min <= 0     # 0 = never contact OFF-family servers (bucket only)
        self.interval = 60.0 / per_min if per_min > 0 else 0.0
        self.next_t = 0.0
        self.lock = threading.Lock()
        self.used = 0

    def acquire(self, deadline: float) -> bool:
        if self.disabled:
            return False
        with self.lock:
            now = time.monotonic()
            t = max(now, self.next_t)
            if t > deadline:
                return False
            self.next_t = t + self.interval
            self.used += 1
        if t > now:
            time.sleep(t - now)
        return True


class Http:
    def __init__(self, timeout: int = 60):
        self.timeout = timeout
        self.lock = threading.Lock()
        self.counts: dict[str, int] = {}

    def get(self, url: str, max_bytes: int = 40 * 1024 * 1024) -> tuple[int, bytes]:
        host = re.sub(r"^https?://([^/]+).*$", r"\1", url)
        with self.lock:
            self.counts[host] = self.counts.get(host, 0) + 1
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:  # noqa: S310 - fixed hosts
                data = r.read(max_bytes + 1)
                if len(data) > max_bytes:
                    return 413, b""
                return r.status, data
        except urllib.error.HTTPError as e:
            return e.code, b""
        except (urllib.error.URLError, TimeoutError, OSError):
            return 0, b""


# --------------------------------------------------------------------------- the run


class Runner:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.urls = dict(DEFAULT_URLS)
        for ov in args.url or []:
            k, _, v = ov.partition("=")
            if k in self.urls and v:
                self.urls[k] = v.rstrip("/")
        self.now = int(time.time())
        self.deadline = time.monotonic() + args.budget_minutes * 60
        self.budget = Budget(args.host_rate)
        self.http = Http()
        self.vocab = load_vocab(args.vocab)
        self.db = sqlite3.connect(args.state, check_same_thread=False, isolation_level=None)
        self.db.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;" + STATE_SCHEMA)
        self.dblock = threading.Lock()
        self.stats: dict[str, int] = {}
        self.slock = threading.Lock()
        self.heap: list = []
        self.hlock = threading.Condition()
        self.seq = 0
        self.s3_done = threading.Event()
        self.tesseract = (not args.no_tesseract) and shutil.which("tesseract") is not None
        self.robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self.rlock = threading.Lock()

    def allowed(self, url: str) -> bool:
        """robots.txt of the URL's host allows our User-Agent there (404 = allowed, 401/403/5xx/no answer = not).
        The bucket (S3) is an open-data store, not a website: not asked."""
        parts = urllib.parse.urlsplit(url)
        root = f"{parts.scheme}://{parts.netloc}"
        with self.rlock:
            if root not in self.robots:
                st, data = self.http.get(root + "/robots.txt", max_bytes=512 * 1024)
                rp = urllib.robotparser.RobotFileParser()
                if st == 200:
                    rp.parse(data.decode("utf-8", "replace").splitlines())
                elif st in (404, 410):
                    rp.allow_all = True
                else:
                    rp.disallow_all = True
                self.robots[root] = rp
                log(f"robots.txt {root}: HTTP {st}")
            rp = self.robots[root]
        ok = rp.can_fetch(USER_AGENT.split("/")[0], url) if rp else False
        if not ok:
            self.stat(f"robots_blocked:{parts.netloc}")
        return ok

    # ------------------------------------------------------------- bookkeeping

    def stat(self, key: str, n: int = 1) -> None:
        with self.slock:
            self.stats[key] = self.stats.get(key, 0) + n

    def record_attempt(self, task: dict, image_id: str, outcome: str, detail: str = "", retry_after: int | None = None) -> None:
        with self.dblock:
            self.db.execute(
                "INSERT OR REPLACE INTO attempts (barcode, field, image_id, outcome, detail, tried_at, retry_after, extractor_version)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (task["c"], task["field"], image_id, outcome, detail[:200], self.now, retry_after, ox.EXTRACTOR_VERSION))
        self.stat(f"{task['field']}:{outcome}")

    def save_result(self, task: dict, ref: list[str], method: str, created: int | None, **kw: Any) -> None:
        imgid, rev, key = ref
        base = f"{self.public_image_base(task['s'])}/{split_path(task['c'])}"
        url = f"{base}/{key}.{rev}.400.jpg" if key != "uploaded" and rev else f"{base}/{imgid}.400.jpg"
        row = {"barcode": task["c"], "field": task["field"], "source": task["s"], "kind": task["k"], "lang": kw.get("lang"),
               "text": kw.get("text"), "nutriments": json.dumps(kw["nutriments"], separators=(",", ":")) if kw.get("nutriments") else None,
               "basis": kw.get("basis"), "serving_qty": kw.get("serving_qty"), "confidence": kw["confidence"], "method": method,
               "image_key": key, "image_id": imgid, "image_rev": rev or None, "image_url": url, "ocr_created_at": created,
               "extracted_at": self.now, "extractor_version": ox.EXTRACTOR_VERSION}
        with self.dblock:
            self.db.execute("INSERT OR REPLACE INTO auto_ocr (" + ",".join(PUBLISHED_COLUMNS) + ") VALUES (" +
                            ",".join("?" * len(PUBLISHED_COLUMNS)) + ")", [row[c] for c in PUBLISHED_COLUMNS])
        self.record_attempt(task, imgid, "ok", f"{method} {kw['confidence']}")
        self.stat(f"saved:{task['k']}:{task['field']}")

    @staticmethod
    def public_image_base(source: str) -> str:
        # Links shown to visitors always point at the project's own image server (never the bucket).
        return DEFAULT_URLS.get(source, DEFAULT_URLS["off"])

    # ------------------------------------------------------------- queue

    def load_tasks(self) -> tuple[list[dict], set[tuple[str, str]]]:
        wanted: set[str] = set()
        if self.args.wanted and os.path.exists(self.args.wanted):
            with open(self.args.wanted, encoding="utf-8", errors="replace") as f:
                for line in f:
                    b = line.strip()
                    if re.fullmatch(r"\d{8,14}", b):
                        wanted.add(b)
                        wanted.add(b.lstrip("0").zfill(13))
                        if len(b) == 13 and b[0] == "0":
                            wanted.add(b[1:])
        attempts: dict[tuple[str, str, str], tuple[str, int | None, int]] = {}
        for b, fld, img, outcome, retry, ver in self.db.execute(
                "SELECT barcode, field, image_id, outcome, retry_after, extractor_version FROM attempts"):
            attempts[(b, fld, img)] = (outcome, retry, ver)
        done: dict[tuple[str, str], str] = {(b, f): i for b, f, i in self.db.execute("SELECT barcode, field, image_id FROM auto_ocr")}
        tasks: list[dict] = []
        current: set[tuple[str, str]] = set()
        opener = gzip.open if self.args.candidates.endswith(".gz") else open
        with opener(self.args.candidates, "rt", encoding="utf-8") as f:
            for line in f:
                try:
                    c = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(c, dict) or not re.fullmatch(r"\d{8,14}", str(c.get("c", ""))):
                    continue
                code = c["c"]
                is_wanted = code in wanted or code.lstrip("0").zfill(13) in wanted
                for fld, refs_key in (("ingredients", "ing"), ("nutrition", "nut")):
                    if fld not in c.get("need", []):
                        continue
                    refs = [r for r in c.get(refs_key) or [] if isinstance(r, list) and len(r) == 3 and str(r[0]).isdigit()]
                    if not refs:
                        continue
                    current.add((code, fld))
                    have = done.get((code, fld))
                    if have is not None and any(r[0] == have for r in refs):
                        continue  # already read from a photo that is still the product's photo
                    todo = []
                    for r in refs:
                        a = attempts.get((code, fld, r[0]))
                        if a and a[2] == ox.EXTRACTOR_VERSION and (a[1] is None or a[1] > self.now):
                            continue  # final outcome with this extractor, or waiting for its retry date
                        todo.append([str(r[0]), str(r[1] or ""), str(r[2])])
                    if not todo:
                        continue
                    if is_wanted:
                        tier = 0
                    elif c.get("k") == "beauty":
                        tier = 1
                    elif c.get("s") == "off" and int(c.get("scans") or 0) > 0:
                        tier = 2
                    else:
                        tier = 3
                    selected_first = 0 if todo[0][2] != "uploaded" else 1
                    tasks.append({"c": code, "s": c.get("s"), "k": c.get("k"), "l": c.get("l") or "", "field": fld,
                                  "refs": todo, "tier": tier, "wanted": is_wanted,
                                  "sort": (tier, -int(c.get("scans") or 0), selected_first, 0 if fld == "ingredients" else 1, code)})
        tasks.sort(key=lambda t: t["sort"])
        return tasks, current

    # ------------------------------------------------------------- OCR sources

    def s3_ocr(self, code: str, imgid: str) -> tuple[str, ox.OcrText | None]:
        base = f"{self.urls['s3']}/{split_path(code)}/{imgid}"
        st, data = self.http.get(base + ".json.gz")
        if st == 200:
            try:
                doc = json.loads(gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data)
            except (ValueError, OSError, EOFError):
                return "bad_json", None
            o = ox.gcv_text(doc)
            return ("ok", o) if o else ("empty_ocr", None)
        if st in (0, 429, 500, 502, 503, 504):   # S3 "SlowDown" is a 503: try again in a few hours
            if st in (429, 503):
                self.stat("s3_throttled")
                time.sleep(5)
            return "network", None
        # 404 (or 403, S3's answer for a missing key without list rights): no OCR file for this image
        if self.tesseract:
            st2, img = self.http.get(base + ".jpg")
            if st2 == 200 and img:
                o = self.run_tesseract(img)
                return ("ok", o) if o else ("tesseract_empty", None)
        return "no_ocr_s3", None

    def host_ocr(self, source: str, code: str, imgid: str, allow_tesseract: bool) -> tuple[str, ox.OcrText | None]:
        base = f"{self.urls[source]}/{split_path(code)}/{imgid}"
        if not self.allowed(base + ".json"):
            return "robots", None
        if not self.budget.acquire(self.deadline):
            return "budget", None
        st, data = self.http.get(base + ".json")
        if st == 200:
            try:
                doc = json.loads(gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data)
            except (ValueError, OSError, EOFError):
                return "bad_json", None
            o = ox.gcv_text(doc)
            return ("ok", o) if o else ("empty_ocr", None)
        if st in (0, 429, 500, 502, 503, 504):
            if st in (429, 503):
                self.stat("host_throttled")
                time.sleep(30)
            return "network", None
        if allow_tesseract and self.tesseract:
            if not self.budget.acquire(self.deadline):
                return "budget", None
            st2, img = self.http.get(base + ".jpg")
            if st2 == 200 and img:
                o = self.run_tesseract(img)
                return ("ok", o) if o else ("tesseract_empty", None)
        return "no_ocr", None

    def run_tesseract(self, img: bytes) -> ox.OcrText | None:
        try:
            p = subprocess.run(["tesseract", "stdin", "stdout", "-l", self.args.tesseract_langs, "--psm", "3"],
                               input=img, capture_output=True, timeout=120, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        text = p.stdout.decode("utf-8", "replace")
        self.stat("tesseract_runs")
        return ox.OcrText(text=text, engine="tesseract") if text.strip() else None

    def robotoff_nutrition(self, code: str) -> ox.NutritionResult | ox.Rejection | None:
        url = f"{self.urls['robotoff']}/predictions?barcode={code}&types=nutrient_extraction&count=5"
        if not self.allowed(url):
            return None
        if not self.budget.acquire(self.deadline):
            return None
        st, data = self.http.get(url)
        self.stat(f"robotoff_http_{st}")
        if st != 200:
            return None
        try:
            doc = json.loads(data)
        except ValueError:
            return None
        preds = doc.get("predictions") if isinstance(doc, dict) else None
        last: ox.Rejection | None = None
        for p in preds or []:
            r = ox.robotoff_nutrition(p)
            if r.ok:
                r.source_image = p.get("source_image") if isinstance(p, dict) else None  # type: ignore[attr-defined]
                return r
            last = r
        return last

    # ------------------------------------------------------------- one task

    def process(self, task: dict, host_mode: bool) -> str:
        """Try the task's photos in order; stop at the first that passes the gates."""
        kind, fld = task["k"], task["field"]
        for ref in task["refs"]:
            if time.monotonic() > self.deadline:
                return "deadline"
            imgid = ref[0]
            if task["s"] == "off" and not host_mode:
                why, o = self.s3_ocr(task["c"], imgid)
                if why == "no_ocr_s3" and task["wanted"]:
                    self.push_host(task, "host")  # users scanned it: ask the image server (rate-limited)
                    return "to_host"
            else:
                why, o = self.host_ocr(task["s"], task["c"], imgid, allow_tesseract=task["wanted"])
            if why == "budget":
                return "deadline"
            if o is None:
                retry = {"no_ocr_s3": RETRY_NO_OCR_S3, "no_ocr": RETRY_NO_OCR_HOST, "network": RETRY_NETWORK,
                         "robots": RETRY_NO_OCR_S3}.get(why, RETRY_NO_OCR_HOST)
                self.record_attempt(task, imgid, why, retry_after=self.now + retry)
                continue
            self.stat(f"ocr:{o.engine}")
            if fld == "ingredients":
                r = ox.extract_ingredients(o, kind, self.vocab.get(kind, set()), task["l"] or None)
                if r.ok:
                    self.save_result(task, ref, o.engine, o.created_at, lang=r.lang if kind == "food" else (r.lang or "en"),
                                     text=r.text, confidence=r.confidence)
                    return "ok"
            else:
                r = ox.extract_nutrition(o.text, o.engine)
                if r.ok:
                    self.save_result(task, ref, o.engine, o.created_at, nutriments=r.values, basis=r.basis,
                                     serving_qty=r.serving_qty, confidence=r.confidence)
                    return "ok"
            self.record_attempt(task, imgid, "rejected", r.reason)
        if fld == "nutrition" and task["s"] == "off" and not self.args.no_robotoff and not task.get("robotoff_done"):
            task["robotoff_done"] = True
            if host_mode:
                return self.robotoff_task(task)
            self.push_host(task, "robotoff")
            return "to_robotoff"
        return "failed"

    def robotoff_task(self, task: dict) -> str:
        r = self.robotoff_nutrition(task["c"])
        if r is None:
            return "deadline" if time.monotonic() > self.deadline else "robotoff_none"
        if not r.ok:
            self.record_attempt(task, "robotoff", "rejected", r.reason, retry_after=self.now + RETRY_NO_OCR_S3)
            return "failed"
        ref = task["refs"][0]
        self.save_result(task, ref, "robotoff", None, nutriments=r.values, basis="100", serving_qty=None, confidence=r.confidence)
        return "ok"

    # ------------------------------------------------------------- threads

    def push_host(self, task: dict, job: str) -> None:
        with self.hlock:
            self.seq += 1
            heapq.heappush(self.heap, (task["sort"], self.seq, job, task))
            self.hlock.notify()

    def host_worker(self) -> None:
        while time.monotonic() < self.deadline:
            with self.hlock:
                while not self.heap and not self.s3_done.is_set() and time.monotonic() < self.deadline:
                    self.hlock.wait(timeout=5)
                if not self.heap:
                    if self.s3_done.is_set():
                        return
                    continue
                _, _, job, task = heapq.heappop(self.heap)
            try:
                res = self.robotoff_task(task) if job == "robotoff" else self.process(task, host_mode=True)
            except Exception as e:  # one bad record must not stop the run
                log(f"host task {task['c']} failed: {e!r}")
                res = "error"
            self.stat(f"host_task:{res}")

    def s3_worker(self, tasks: list[dict], pos: list[int], lock: threading.Lock) -> None:
        while time.monotonic() < self.deadline:
            with lock:
                if pos[0] >= len(tasks):
                    return
                task = tasks[pos[0]]
                pos[0] += 1
            try:
                res = self.process(task, host_mode=False)
            except Exception as e:
                log(f"s3 task {task['c']} failed: {e!r}")
                res = "error"
            self.stat(f"s3_task:{res}")

    def run(self) -> int:
        t0 = time.monotonic()
        try:
            tasks, current = self.load_tasks()
        except (OSError, EOFError) as e:
            log(f"INPUT ERROR: {e}")
            return 2
        by_tier: dict[str, int] = {}
        for t in tasks:
            by_tier[f"tier{t['tier']}:{t['k']}:{t['field']}"] = by_tier.get(f"tier{t['tier']}:{t['k']}:{t['field']}", 0) + 1
        log(f"{len(tasks):,} tasks to do ({json.dumps(by_tier, sort_keys=True)}); tesseract={'on' if self.tesseract else 'off'}")
        s3_tasks = [t for t in tasks if t["s"] == "off"]
        for t in tasks:
            if t["s"] != "off":
                self.push_host(t, "host")
        pos, lock = [0], threading.Lock()
        s3_threads = [threading.Thread(target=self.s3_worker, args=(s3_tasks, pos, lock), daemon=True) for _ in range(max(1, self.args.s3_workers))]
        host = threading.Thread(target=self.host_worker, daemon=True)
        for th in s3_threads:
            th.start()
        host.start()
        last_log = time.monotonic()
        while any(th.is_alive() for th in s3_threads):
            time.sleep(1)
            if time.monotonic() - last_log > 300:
                last_log = time.monotonic()
                log(f"progress: s3 {pos[0]:,}/{len(s3_tasks):,}, host queue {len(self.heap):,}, {json.dumps(self.stats, sort_keys=True)}")
        self.s3_done.set()
        with self.hlock:
            self.hlock.notify_all()
        host.join(timeout=max(0.0, self.deadline - time.monotonic()) + 180)

        pruned = self.prune(current)
        remaining = max(0, len(s3_tasks) - pos[0]) + len(self.heap)
        return self.publish(tasks_total=len(tasks), remaining=remaining, pruned=pruned, by_tier=by_tier, seconds=time.monotonic() - t0)

    def prune(self, current: set[tuple[str, str]]) -> int:
        """Drop results for products that no longer need them (completed upstream, photo removed).
        Skipped when the candidate list looks truncated (< 50 % of the previous run's)."""
        prev = self.db.execute("SELECT v FROM meta WHERE k = 'candidates'").fetchone()
        prev_n = int(prev[0]) if prev and str(prev[0]).isdigit() else 0
        if prev_n and len(current) < prev_n * 0.5:
            log(f"candidate list has {len(current):,} entries vs {prev_n:,} last run: not pruning")
            return 0
        stale = [(b, f) for b, f in self.db.execute("SELECT barcode, field FROM auto_ocr") if (b, f) not in current]
        with self.dblock:
            self.db.execute("BEGIN")
            self.db.executemany("DELETE FROM auto_ocr WHERE barcode = ? AND field = ?", stale)
            self.db.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('candidates', ?)", (str(len(current)),))
            self.db.execute("COMMIT")
        return len(stale)

    # ------------------------------------------------------------- outputs

    def publish(self, tasks_total: int, remaining: int, pruned: int, by_tier: dict, seconds: float) -> int:
        out = self.args.out_dir
        os.makedirs(out, exist_ok=True)
        build_id = self.args.build_id or dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M")
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        pub = os.path.join(out, "tellidar-auto-ocr.sqlite")
        if os.path.exists(pub):
            os.remove(pub)
        p = sqlite3.connect(pub)
        p.executescript("PRAGMA page_size=4096; PRAGMA journal_mode=OFF;" + STATE_SCHEMA.split("CREATE TABLE IF NOT EXISTS attempts")[0]
                        + "CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);")
        p.execute("ATTACH DATABASE ? AS st", (self.args.state,))
        p.execute("INSERT INTO auto_ocr SELECT " + ",".join(PUBLISHED_COLUMNS) + " FROM st.auto_ocr")
        p.commit()
        p.execute("DETACH DATABASE st")
        counts = {f"{k}:{f}": n for k, f, n in p.execute("SELECT kind, field, COUNT(*) FROM auto_ocr GROUP BY kind, field")}
        rows = p.execute("SELECT COUNT(*) FROM auto_ocr").fetchone()[0]
        products = p.execute("SELECT COUNT(DISTINCT barcode) FROM auto_ocr").fetchone()[0]
        meta = {"kind": "tellidar-auto-ocr", "format": "1", "build_id": build_id, "built_at": str(self.now),
                "extractor_version": str(ox.EXTRACTOR_VERSION), "rows": str(rows),
                "licence": "Text read from Open Food Facts family product photos (CC BY-SA 3.0); product data ODbL 1.0. See ATTRIBUTION.md."}
        p.executemany("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", meta.items())
        p.commit()
        res = p.execute("PRAGMA integrity_check").fetchone()[0]
        p.execute("PRAGMA journal_mode=DELETE")
        p.close()
        if res != "ok":
            log(f"INTEGRITY ERROR {res}")
            return 2
        name = f"tellidar-auto-ocr-{build_id}.sqlite.gz"
        gz_path = os.path.join(out, name)
        db_sha = _gzip_file(pub, gz_path)
        state_gz = os.path.join(out, "auto-ocr-state.sqlite.gz")
        self.db.close()
        _gzip_file(self.args.state, state_gz)
        index = {
            "format": 1, "kind": "tellidar-auto-ocr", "build_id": build_id,
            "built_at": dt.datetime.fromtimestamp(self.now, dt.timezone.utc).isoformat(), "built_at_t": self.now,
            "extractor_version": ox.EXTRACTOR_VERSION, "file": name, "asset_base_url": self.args.asset_base_url,
            "gz_size": os.path.getsize(gz_path), "gz_sha256": _sha256(gz_path),
            "db_size": os.path.getsize(pub), "db_sha256": db_sha, "rows": rows, "products": products, "counts": counts,
            "licence": {"photos_text": "CC BY-SA 3.0 https://creativecommons.org/licenses/by-sa/3.0/",
                        "database": "ODbL-1.0 https://opendatacommons.org/licenses/odbl/1-0/",
                        "attribution": "Ingredient lists and nutrition values read automatically from product photos of Open Food Facts, "
                                       "Open Beauty Facts and Open Pet Food Facts (CC BY-SA). Not checked by a person."},
        }
        with open(os.path.join(out, "auto-ocr-index.json"), "w", encoding="utf-8") as f:
            json.dump(index, f, indent=2, ensure_ascii=False)
        os.remove(pub)
        run = {"build_id": build_id, "seconds": round(seconds), "tasks": tasks_total, "remaining": remaining, "pruned": pruned,
               "by_tier": by_tier, "stats": self.stats, "http": self.http.counts, "host_budget_used": self.budget.used,
               "rows": rows, "products": products, "counts": counts}
        with open(os.path.join(out, "auto-ocr-run.json"), "w", encoding="utf-8") as f:
            json.dump(run, f, indent=2, ensure_ascii=False, sort_keys=True)
        log(f"OK {build_id}: {rows:,} rows for {products:,} products {counts}; {tasks_total - remaining:,}/{tasks_total:,} tasks this run, "
            f"{remaining:,} left; pruned {pruned:,}; {round(seconds)} s")
        print(json.dumps({"build_id": build_id, "rows": rows, "products": products, "remaining": remaining}))
        return 0


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(8 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _gzip_file(src: str, dst: str) -> str:
    """gzip src to dst (reproducible: mtime 0, no name); returns the sha256 of the uncompressed bytes."""
    h = hashlib.sha256()
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        with gzip.GzipFile(filename="", mode="wb", fileobj=fo, compresslevel=6, mtime=0) as gz:
            for b in iter(lambda: fi.read(8 << 20), b""):
                h.update(b)
                gz.write(b)
    return h.hexdigest()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--candidates", required=True)
    ap.add_argument("--vocab")
    ap.add_argument("--state", required=True, help="resume state (created when missing)")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--wanted", help="barcodes Tellidar users scanned that came back incomplete (one per line)")
    ap.add_argument("--budget-minutes", type=float, default=300)
    ap.add_argument("--host-rate", type=float, default=15,
                    help="max requests/minute to OFF-family servers (images, Robotoff), total; 0 = bucket only")
    ap.add_argument("--s3-workers", type=int, default=8)
    ap.add_argument("--no-robotoff", action="store_true")
    ap.add_argument("--no-tesseract", action="store_true")
    ap.add_argument("--tesseract-langs", default=TESS_LANGS)
    ap.add_argument("--build-id")
    ap.add_argument("--asset-base-url", default="")
    ap.add_argument("--url", action="append", help="override a base URL (tests): s3=, off=, obf=, opff=, robotoff=")
    args = ap.parse_args(argv)
    os.makedirs(os.path.dirname(os.path.abspath(args.state)), exist_ok=True)
    return Runner(args).run()


if __name__ == "__main__":
    sys.exit(main())
