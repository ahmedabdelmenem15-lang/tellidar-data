#!/usr/bin/env python3
"""
Daily patch for the Tellidar mirror, built from the official delta exports.

    python build/delta.py --index current/index.json --out-dir out \
        [--source off=<delta base URL or local dir> ...]   # default: the 4 official delta folders

Each project publishes daily delta files for the last 14 days, listed in <base>/index.txt and
named <project>_products_<first change unix time>_<last change unix time>.json.gz (one product
per line, written by mongoexport). This script:

  1. reads the current index.json (the full build's manifest + the patches published since),
  2. takes, per source, the watermark = newest last_modified_t already covered,
  3. streams every delta file that reaches past the watermark, normalises each product with the
     SAME code as the full build (mirror_common.normalize_product), keeps the newest version of
     each barcode (temporary SQLite, so memory stays flat),
  4. writes patch-<build>-<seq>.jsonl.gz (one mirror row per line) and an updated index.json.

DELETIONS: mongoexport deltas cannot tell which products were deleted (OFF /data page). A patch
therefore only adds or updates rows; products deleted upstream disappear at the next weekly full
rebuild. Never run on deltas alone for more than a few weeks.

Exit codes: 0 ok (patch written, or nothing new), 2 input error, 4 gap (deltas no longer reach
back to the watermark: run a full build).
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mirror_common as mc  # noqa: E402
import usda  # noqa: E402


def list_delta_files(base: str) -> list[str]:
    if re.match(r"^https?://", base):
        req = urllib.request.Request(base.rstrip("/") + "/index.txt", headers={"User-Agent": mc.USER_AGENT})
        with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310 - fixed https URLs
            text = r.read().decode("utf-8", "replace")
    else:
        with open(os.path.join(base, "index.txt"), encoding="utf-8") as f:
            text = f.read()
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def file_spec(base: str, name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
        raise ValueError(f"unexpected delta file name {name!r}")
    return base.rstrip("/") + "/" + name if re.match(r"^https?://", base) else os.path.join(base, name)


def current_watermarks(index: dict) -> tuple[dict[str, int], bool]:
    """Per-source newest last_modified_t covered so far, and whether a patch already exists."""
    manifest = index["manifest"]
    marks = {s: int(m.get("max_last_modified") or 0) for s, m in manifest.get("sources", {}).items()}
    patches = index.get("patches") or []
    if patches:
        for s, v in (patches[-1].get("to_watermarks") or {}).items():
            marks[s] = max(marks.get(s, 0), int(v))
    return marks, bool(patches)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--index", required=True, help="current index.json (from the latest release)")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--source", action="append", help="<source>=<delta base URL or local dir>")
    ap.add_argument("--first-overlap", type=int, default=86400,
                    help="seconds re-read before the full build's watermark for the first patch (export snapshot skew)")
    ap.add_argument("--keep-empty", action="store_true")
    ap.add_argument("--refresh", help="usda-refresh.jsonl.gz of the full build: what USDA's newest maker records gave to products "
                                      "of Open Food Facts; repeated on a changed product while its ingredient list is still the same")
    args = ap.parse_args(argv)
    refresh = usda.read_refresh(args.refresh) if args.refresh and os.path.exists(args.refresh) else {}
    if refresh:
        mc.log(f"maker records to repeat: {len(refresh):,}")

    with open(args.index, encoding="utf-8") as f:
        index = json.load(f)
    manifest = index["manifest"]
    if int(manifest.get("schema_version", 0)) != mc.MIRROR_SCHEMA_VERSION:
        mc.log("schema version of the installed build differs from this code: run a full build")
        return 4
    bases = {}
    for it in args.source or []:
        k, _, v = it.partition("=")
        if k not in mc.SOURCES:
            raise SystemExit(f"unknown source {k}")
        bases[k] = v
    if not bases:
        # Only the OFF family publishes deltas. USDA rows (source "usda") change only with the weekly full
        # build; an OFF delta row for the same barcode replaces a USDA row (it has no last-modified time).
        bases = {s: mc.SOURCES[s]["delta_base"] for s in manifest.get("sources", {}) if s in mc.SOURCES}

    marks, has_patches = current_watermarks(index)
    os.makedirs(args.out_dir, exist_ok=True)
    tmp_db = os.path.join(args.out_dir, "delta-work.sqlite")
    if os.path.exists(tmp_db):
        os.remove(tmp_db)
    con = sqlite3.connect(tmp_db)
    con.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;")
    con.executescript(mc.SCHEMA_SQL)
    now = int(time.time())
    used: dict[str, list[str]] = {}
    thresholds: dict[str, int] = {}
    new_marks = dict(marks)
    stats: dict[str, dict] = {}

    for source, base in bases.items():
        mark = marks.get(source, 0)
        threshold = mark - (0 if has_patches else args.first_overlap)
        thresholds[source] = threshold
        pat = re.compile(r"^" + re.escape(mc.SOURCES[source]["delta_prefix"]) + r"(\d+)_(\d+)\.json\.gz$")
        try:
            names = list_delta_files(base)
        except OSError as e:
            mc.log(f"[{source}] cannot read delta index: {e}")
            return 2
        files = sorted((int(m.group(1)), int(m.group(2)), n) for n in names if (m := pat.match(n)))
        if not files:
            mc.log(f"[{source}] no delta files listed")
            continue
        if files[0][0] > threshold:
            mc.log(f"[{source}] GAP: oldest delta starts at {files[0][0]}, watermark is {threshold}: a full rebuild is needed")
            return 4
        wanted = [f for f in files if f[1] >= threshold]
        st = {"files": 0, "lines": 0, "kept": 0, "older": 0, "bad_code": 0, "empty": 0, "invalid_json": 0}
        batch = []
        for _frm, _to, name in wanted:
            st["files"] += 1
            used.setdefault(source, []).append(name)
            try:
                ex = mc.Export(file_spec(base, name))
                for line in ex.lines():
                    st["lines"] += 1
                    try:
                        doc = mc.json_loads(line)
                    except ValueError:
                        st["invalid_json"] += 1
                        continue
                    row, why = mc.normalize_product(doc, source, now, args.keep_empty)
                    if row is None:
                        st[why] = st.get(why, 0) + 1
                        continue
                    lm = row["off_last_modified"] or 0
                    if lm < threshold:
                        st["older"] += 1
                        continue
                    st["kept"] += 1
                    if source == "off" and row["barcode"] in refresh and usda.refresh_patch_row(row, refresh[row["barcode"]]):
                        st["maker_record"] = st.get("maker_record", 0) + 1
                    new_marks[source] = max(new_marks.get(source, 0), lm)
                    batch.append(tuple(row[c] for c in mc.ROW_COLUMNS))
                    if len(batch) >= 5000:
                        con.executemany(mc.UPSERT_SQL, batch)
                        batch.clear()
                ex.finish()
            except (OSError, EOFError) as e:
                mc.log(f"[{source}] input error in {name}: {e}")
                return 2
        if batch:
            con.executemany(mc.UPSERT_SQL, batch)
        con.commit()
        stats[source] = st
        mc.log(f"[{source}] {st['files']} delta files, {st['lines']:,} lines, {st['kept']:,} changes since {threshold}")

    progressed = any(new_marks.get(s, 0) > marks.get(s, 0) for s in new_marks)
    rows = con.execute("SELECT COUNT(*) FROM off_products").fetchone()[0]
    if rows == 0 or not progressed:
        con.close()
        os.remove(tmp_db)
        mc.log("nothing new since the last patch")
        print(json.dumps({"patch": None}))
        return 0

    seq = len(index.get("patches") or []) + 1
    name = f"patch-{index['build_id']}-{seq:04d}.jsonl.gz"
    path = os.path.join(args.out_dir, name)
    per_source: dict[str, int] = {}
    with open(path, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=6, mtime=0) as gz:
        cols = ", ".join(mc.ROW_COLUMNS)
        for r in con.execute(f"SELECT {cols} FROM off_products ORDER BY barcode"):
            d = dict(zip(mc.ROW_COLUMNS, r))
            per_source[d["source"]] = per_source.get(d["source"], 0) + 1
            gz.write((mc.json_dumps(d) + "\n").encode("utf-8"))
    con.close()
    os.remove(tmp_db)
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    entry = {
        "seq": seq, "name": name, "build_id": index["build_id"], "schema_version": mc.MIRROR_SCHEMA_VERSION,
        "created_at": dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(),
        "rows": rows, "rows_per_source": per_source, "size": os.path.getsize(path), "sha256": h.hexdigest(),
        "from_watermarks": thresholds, "to_watermarks": new_marks, "delta_files": used, "stats": stats,
    }
    index.setdefault("patches", []).append(entry)
    index["updated_at"] = entry["created_at"]
    with open(os.path.join(args.out_dir, "index.json"), "w", encoding="utf-8") as f:
        json.dump(index, f, indent=2, ensure_ascii=False)
    with open(os.path.join(args.out_dir, name.replace(".jsonl.gz", ".json")), "w", encoding="utf-8") as f:
        json.dump(entry, f, indent=2, ensure_ascii=False)
    mc.log(f"OK {name}: {rows:,} rows ({per_source})")
    print(json.dumps({"patch": name, "rows": rows, "seq": seq}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
