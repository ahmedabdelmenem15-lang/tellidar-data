#!/usr/bin/env python3
"""
Full build of the Tellidar product mirror (Open Food Facts + Open Beauty Facts + Open Pet Food
Facts + Open Products Facts) into ONE SQLite file, then split into gzipped release parts.

    python build/build_mirror.py --out-dir out \
        [--source off=<url-or-path> ...]          # default: the 4 official JSONL exports
        [--previous-manifest prev/manifest.json]  # truncated-export guard (>5% drop -> refuse)
        [--min-rows off=3000000 ...]              # absolute floors (first build has no previous)
        [--asset-base-url https://github.com/OWNER/REPO/releases/download/TAG/]

Memory-safe: every export is streamed (HTTP -> gunzip -> line by line), only the slim row is
kept, rows are written in batches. Nothing decompressed is ever stored on disk except the
SQLite file itself.

Exit codes: 0 ok, 2 input error (download/truncated gzip), 3 guard refused (row counts dropped).
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import csv
import datetime as dt
import gzip
import hashlib
import json
import os
import sqlite3
import sys
import time
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ocr"))
import mirror_common as mc  # noqa: E402
import usda  # noqa: E402
from ocr_candidates import CandidateCollector  # noqa: E402

DB_NAME = "tellidar-mirror.sqlite"
MAX_PART_GZ = int(1.9 * 1024 ** 3)       # hard limit per release asset (GitHub: < 2 GiB)
MAX_CHUNK_RAW = int(1.8 * 1024 ** 3)     # raw slice; gzip of a slice is never much larger than the slice


def parse_kv(items: list[str] | None, cast=str, extra: tuple[str, ...] = ()) -> dict:
    out = {}
    allowed = list(mc.SOURCES) + list(extra)
    for it in items or []:
        k, sep, v = it.partition("=")
        if not sep or k not in allowed:
            raise SystemExit(f"bad value {it!r}: expected <source>=<value>, source in {allowed}")
        out[k] = cast(v)
    return out


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(8 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def load_source(con: sqlite3.Connection, source: str, spec: str, fetched_at: int, keep_empty: bool, batch_size: int,
                payload_encoding: str = "zlib", collector: CandidateCollector | None = None) -> dict:
    mc.log(f"[{source}] reading {spec}")
    ex = mc.Export(spec)
    stats = {"name": mc.SOURCES[source]["name"], "url": spec, "lines": 0, "kept": 0, "bad_code": 0,
             "empty": 0, "invalid_json": 0, "not_object": 0, "max_last_modified": 0}
    batch: list[tuple] = []
    t0 = time.time()
    cur = con.cursor()
    for line in ex.lines():
        stats["lines"] += 1
        try:
            doc = mc.json_loads(line)
        except ValueError:
            stats["invalid_json"] += 1
            continue
        row, why = mc.normalize_product(doc, source, fetched_at, keep_empty)
        if row is None:
            stats[why] = stats.get(why, 0) + 1
            continue
        stats["kept"] += 1
        if collector is not None:
            # Auto-OCR side output: products missing ingredients/nutrition that have a photo of them.
            collector.observe(doc, source, row)
        if row["off_last_modified"] and row["off_last_modified"] > stats["max_last_modified"]:
            stats["max_last_modified"] = row["off_last_modified"]
        row["payload"] = mc.encode_payload(row["payload"], payload_encoding)
        batch.append(tuple(row[c] for c in mc.ROW_COLUMNS))
        if len(batch) >= batch_size:
            cur.executemany(mc.UPSERT_SQL, batch)
            batch.clear()
        if stats["lines"] % 500_000 == 0:
            mc.log(f"[{source}] {stats['lines']:,} lines, {stats['kept']:,} kept, {stats['lines'] / max(1e-9, time.time() - t0):,.0f} lines/s")
    if batch:
        cur.executemany(mc.UPSERT_SQL, batch)
    con.commit()
    info = ex.finish()
    stats.update(export_bytes=info["bytes"], export_sha256=info["sha256"], export_last_modified=info["last_modified"])
    if stats["lines"] and stats["invalid_json"] / stats["lines"] > 0.01:
        raise IOError(f"[{source}] {stats['invalid_json']} invalid JSON lines out of {stats['lines']} (corrupt export?)")
    mc.log(f"[{source}] done: {stats['lines']:,} lines, {stats['kept']:,} kept, {stats['bad_code']:,} bad codes, {stats['empty']:,} empty")
    return stats


# USDA rows shrink whenever Open Food Facts adds products USDA also has (OFF wins), and change with each
# twice-yearly USDA release: a looser drop limit than for the OFF family exports.
SOURCE_MAX_DROP = {usda.SOURCE: 0.30}


def guard(counts: dict[str, int], total: int, previous: dict | None, max_drop: float, floors: dict[str, int]) -> list[str]:
    """Problems that must block publishing (empty list = OK)."""
    problems = []
    for s, floor in floors.items():
        if counts.get(s, 0) < floor:
            problems.append(f"{s}: {counts.get(s, 0)} rows < minimum {floor}")
    if previous:
        prev_counts = {s: int(v.get("rows", 0)) for s, v in previous.get("sources", {}).items()}
        for s, prev in prev_counts.items():
            now = counts.get(s, 0)
            limit = max(max_drop, SOURCE_MAX_DROP.get(s, 0.0))
            if prev > 0 and now < prev * (1 - limit):
                problems.append(f"{s}: {now} rows is {100 * (1 - now / prev):.1f}% below the previous build ({prev})")
        # The total leaves out the sources with their own looser limit (USDA), checked above.
        prev_total = int(previous.get("total_rows", 0)) - sum(prev_counts.get(s, 0) for s in SOURCE_MAX_DROP)
        total = total - sum(counts.get(s, 0) for s in SOURCE_MAX_DROP)
        if prev_total > 0 and total < prev_total * (1 - max_drop):
            problems.append(f"total: {total} rows is {100 * (1 - total / prev_total):.1f}% below the previous build ({prev_total})")
    return problems


def _compress_slice(args: tuple) -> dict:
    db_path, part_path, index, offset, size = args
    raw_sha = hashlib.sha256()
    with open(db_path, "rb") as src, open(part_path, "wb") as dst:
        src.seek(offset)
        # mtime=0 and no file name: identical input -> identical part (reproducible builds).
        with gzip.GzipFile(filename="", mode="wb", fileobj=dst, compresslevel=6, mtime=0) as gz:
            left = size
            while left > 0:
                b = src.read(min(8 << 20, left))
                if not b:
                    raise IOError("database shrank while splitting")
                raw_sha.update(b)
                gz.write(b)
                left -= len(b)
    gz_size = os.path.getsize(part_path)
    if gz_size >= MAX_PART_GZ:
        raise IOError(f"{part_path} is {gz_size} bytes, over the 1.9 GiB limit: lower --chunk-size")
    return {"name": os.path.basename(part_path), "index": index, "raw_offset": offset, "raw_size": size,
            "raw_sha256": raw_sha.hexdigest(), "gz_size": gz_size, "gz_sha256": sha256_file(part_path)}


def split(db_path: str, parts_dir: str, chunk: int, workers: int) -> list[dict]:
    """Cut the database into raw slices of `chunk` bytes and gzip each slice separately.

    Each part is an independent .gz file (< 1.9 GiB), so the server can download, verify and
    inflate one part per cron run (resumable, every step well under Hostinger's 300 s), and
    place it at raw_offset in the reassembled file.
    """
    os.makedirs(parts_dir, exist_ok=True)
    size = os.path.getsize(db_path)
    jobs = []
    for i, off in enumerate(range(0, size, chunk)):
        jobs.append((db_path, os.path.join(parts_dir, f"{DB_NAME}.part{i:03d}.gz"), i, off, min(chunk, size - off)))
    if workers <= 1 or len(jobs) == 1:
        return [_compress_slice(j) for j in jobs]
    with cf.ProcessPoolExecutor(max_workers=workers) as pool:
        return sorted(pool.map(_compress_slice, jobs), key=lambda p: p["index"])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--source", action="append", help="<source>=<url or path>; repeatable; default: all 4 official exports")
    ap.add_argument("--previous-manifest")
    ap.add_argument("--max-drop", type=float, default=0.05, help="max allowed drop vs previous build (default 0.05 = 5%%)")
    ap.add_argument("--allow-drop", action="store_true", help="publish even if the guard fails (manual override)")
    ap.add_argument("--min-rows", action="append", help="<source>=<n> absolute floor (source may be usda)")
    ap.add_argument("--usda", help="USDA FoodData Central Branded Foods CSV zip (or a folder of its CSV files): "
                                   "adds source 'usda' for barcodes no OFF family database has")
    ap.add_argument("--usda-new", help="fdc-new.jsonl.gz of build/fdc_new.py: label records USDA published after that zip")
    ap.add_argument("--usda-release-url", help="official URL of that zip (recorded in the manifest)")
    ap.add_argument("--chunk-size", type=int, default=1024 ** 3, help="raw bytes per part (default 1 GiB, max 1.8 GiB)")
    ap.add_argument("--keep-empty", action="store_true", help="keep records with no name, ingredients, nutrition or image")
    ap.add_argument("--batch", type=int, default=5000)
    ap.add_argument("--workers", type=int, default=max(1, min(4, os.cpu_count() or 1)))
    ap.add_argument("--build-id", help="default: UTC time YYYYMMDD-HHMM")
    ap.add_argument("--asset-base-url", default="", help="URL prefix where the parts will be downloadable (release download URL)")
    ap.add_argument("--integrity", choices=["quick", "full", "none"], default="full")
    ap.add_argument("--keep-db", action="store_true", help="keep the uncompressed SQLite file after splitting")
    ap.add_argument("--no-ocr-candidates", action="store_true",
                    help="do not write ocr-candidates.jsonl.gz / ocr-vocab.json.gz (auto-OCR workflow input)")
    ap.add_argument("--payload", choices=mc.PAYLOAD_ENCODINGS, default="zlib",
                    help="payload storage: zlib-compressed JSON (default, about half the size) or plain JSON")
    args = ap.parse_args(argv)

    if not 4096 <= args.chunk_size <= MAX_CHUNK_RAW:
        raise SystemExit("--chunk-size must be between 4096 and 1.8 GiB")
    specs = parse_kv(args.source) or {s: v["jsonl"] for s, v in mc.SOURCES.items()}
    floors = parse_kv(args.min_rows, int, extra=(usda.SOURCE,))
    previous = None
    if args.previous_manifest and os.path.exists(args.previous_manifest):
        with open(args.previous_manifest, encoding="utf-8") as f:
            previous = json.load(f)
        if "manifest" in previous:  # an index.json was given
            previous = previous["manifest"]

    os.makedirs(args.out_dir, exist_ok=True)
    now = int(time.time())
    build_id = args.build_id or dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y%m%d-%H%M")
    db_path = os.path.join(args.out_dir, DB_NAME)
    for p in (db_path, db_path + "-journal"):
        if os.path.exists(p):
            os.remove(p)
    os.environ.setdefault("SQLITE_TMPDIR", os.path.abspath(args.out_dir))

    con = sqlite3.connect(db_path)
    con.executescript("""
        PRAGMA page_size = 4096;
        PRAGMA journal_mode = OFF;
        PRAGMA synchronous = OFF;
        PRAGMA locking_mode = EXCLUSIVE;
        PRAGMA cache_size = -262144;
    """)
    con.executescript(mc.SCHEMA_SQL)
    sources_meta: dict[str, dict] = {}
    collector = None if args.no_ocr_candidates else CandidateCollector(args.out_dir)
    try:
        for source in mc.SOURCES:  # fixed priority order
            if source in specs:
                sources_meta[source] = load_source(con, source, specs[source], now, args.keep_empty, args.batch, args.payload,
                                                   collector)
        if args.usda:
            # After the OFF family (OFF wins), before the full-text index is built.
            sources_meta[usda.SOURCE] = usda.load(con, args.usda, now, args.out_dir, args.payload, args.batch,
                                                  release_url=args.usda_release_url, new_records=args.usda_new)
    except (OSError, EOFError, ValueError, zipfile.BadZipFile, csv.Error) as e:
        mc.log(f"INPUT ERROR: {e}")
        con.close()
        return 2
    ocr_info = collector.finish() if collector is not None else None
    if ocr_info:
        mc.log(f"auto-OCR candidates: {json.dumps(ocr_info['stats'])}; vocabulary {ocr_info['vocab_words']}")

    mc.log("building full-text index")
    con.executescript(mc.FTS_SQL)
    con.execute("INSERT INTO off_products_fts(off_products_fts) VALUES ('rebuild')")
    con.execute("INSERT INTO off_products_fts(off_products_fts) VALUES ('optimize')")
    con.executescript(mc.TRIGGERS_SQL)
    counts = {s: n for s, n in con.execute("SELECT source, COUNT(*) FROM off_products GROUP BY source")}
    total = con.execute("SELECT COUNT(*) FROM off_products").fetchone()[0]
    for s, meta in sources_meta.items():
        meta["rows"] = counts.get(s, 0)
        meta["duplicates_superseded"] = meta["kept"] - meta["rows"]
    con.execute("DELETE FROM mirror_counts")
    con.executemany("INSERT INTO mirror_counts (source, rows) VALUES (?, ?)", sorted(counts.items()))
    meta_rows = {
        "build_id": build_id, "built_at": str(now), "schema_version": str(mc.MIRROR_SCHEMA_VERSION),
        "normalizer_version": str(mc.NORMALIZER_VERSION), "total_rows": str(total), "applied_seq": "0",
        "watermarks": mc.json_dumps({s: m["max_last_modified"] for s, m in sources_meta.items()}),
        "licence": "ODbL-1.0 (database), DbCL-1.0 (contents); see ATTRIBUTION.md"
                   + ("; rows with source 'usda': USDA FoodData Central, public domain (CC0-1.0)" if args.usda else ""),
        "payload_encoding": args.payload,
    }
    con.executemany("INSERT OR REPLACE INTO mirror_meta (k, v) VALUES (?, ?)", meta_rows.items())
    con.commit()
    con.execute("PRAGMA optimize")
    if args.integrity != "none":
        mc.log(f"{args.integrity} integrity check")
        res = con.execute("PRAGMA integrity_check" if args.integrity == "full" else "PRAGMA quick_check").fetchone()[0]
        if res != "ok":
            mc.log(f"INTEGRITY ERROR: {res}")
            return 2
        con.execute("INSERT INTO off_products_fts(off_products_fts) VALUES ('integrity-check')")
    con.execute("PRAGMA locking_mode = NORMAL")
    con.execute("PRAGMA journal_mode = DELETE")  # server applies patches with a rollback journal
    con.commit()
    con.close()

    problems = guard(counts, total, previous, args.max_drop, floors)
    guard_info = {"max_drop": args.max_drop, "previous_build": previous.get("build_id") if previous else None,
                  "problems": problems, "overridden": bool(problems and args.allow_drop)}
    if problems:
        for p in problems:
            mc.log("GUARD: " + p)
        with open(os.path.join(args.out_dir, "guard-failed.json"), "w", encoding="utf-8") as f:
            json.dump({"build_id": build_id, "counts": counts, "total_rows": total, **guard_info}, f, indent=2)
        if not args.allow_drop:
            mc.log("refusing to publish: row counts dropped (truncated export?). Re-run later or pass --allow-drop.")
            return 3

    mc.log("hashing and splitting")
    db_size = os.path.getsize(db_path)
    db_sha = sha256_file(db_path)
    parts = split(db_path, os.path.join(args.out_dir, "parts"), args.chunk_size, args.workers)
    if not args.keep_db:
        os.remove(db_path)

    manifest = {
        "format": 1,
        "kind": "tellidar-off-mirror",
        "build_id": build_id,
        "release_tag": "mirror-" + build_id,
        "built_at": dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(),
        "built_at_t": now,
        "schema_version": mc.MIRROR_SCHEMA_VERSION,
        "normalizer_version": mc.NORMALIZER_VERSION,
        "payload_encoding": args.payload,
        "asset_base_url": args.asset_base_url,
        "licence": {
            "database": "ODbL-1.0 https://opendatacommons.org/licenses/odbl/1-0/",
            "contents": "DbCL-1.0 https://opendatacommons.org/licenses/dbcl/1-0/",
            "attribution": "Contains data from Open Food Facts, Open Beauty Facts, Open Pet Food Facts and "
                           "Open Products Facts, available under the Open Database License (ODbL).",
            **({"usda": usda.ATTRIBUTION} if args.usda else {}),
        },
        "sources": sources_meta,
        "total_rows": total,
        "db": {"file": DB_NAME, "size": db_size, "sha256": db_sha},
        "parts": parts,
        "guard": guard_info,
        "ocr": ocr_info,
    }
    with open(os.path.join(args.out_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    index = {"format": 1, "build_id": build_id, "release_tag": manifest["release_tag"],
             "asset_base_url": args.asset_base_url, "updated_at": manifest["built_at"],
             "manifest": manifest, "patches": []}
    with open(os.path.join(args.out_dir, "index.json"), "w", encoding="utf-8") as f:
        json.dump(index, f, indent=2, ensure_ascii=False)
    gz_total = sum(p["gz_size"] for p in parts)
    mc.log(f"OK build {build_id}: {total:,} rows, db {db_size / 1e9:.2f} GB, {len(parts)} parts, {gz_total / 1e9:.2f} GB gz")
    print(json.dumps({"build_id": build_id, "total_rows": total, "counts": counts, "parts": len(parts)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
