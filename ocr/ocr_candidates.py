"""
Weekly side output of build_mirror.py for the auto-OCR workflow (auto_ocr.py):

  ocr-candidates.jsonl.gz   one line per product that lacks what a Tellidar score needs and has a
                            photo that may show it:
                              {"c": barcode, "s": source, "k": "beauty"|"food", "l": product lang,
                               "need": ["ingredients", "nutrition"], "scans": unique_scans_n,
                               "ing": [[imgid, rev, key], ...]   ingredients photos, best first
                               "nut": [[imgid, rev, key], ...]}  selected nutrition photos
  ocr-vocab.json.gz         words seen in human-entered ingredient lists (OBF -> "beauty",
                            OFF -> "food"), used by the quality gates to reject OCR garbage.

Both come from the same export lines the mirror is built from (no extra download). They are
derived from ODbL data and published with the mirror release under the same licence.
"""
from __future__ import annotations

import gzip
import json
import os
import re
from collections import Counter
from typing import Any

try:
    from ocr_extract import norm_words  # type: ignore
except ImportError:  # imported as ocr.ocr_candidates
    from .ocr_extract import norm_words  # type: ignore

CANDIDATES_NAME = "ocr-candidates.jsonl.gz"
VOCAB_NAME = "ocr-vocab.json.gz"
VOCAB_VERSION = 1
MAX_UPLOADED = 6            # unselected photos tried per product (newest first) for an ingredient list
VOCAB_MIN_COUNT = {"beauty": 3, "food": 5}
VOCAB_PRUNE_AT = 6_000_000  # distinct words per counter before rare ones are dropped (memory bound)
KIND_OF_SOURCE = {"off": "food", "obf": "beauty", "opff": "food"}  # opf: nothing Tellidar can score

_SEL_KEY = re.compile(r"^(ingredients|nutrition)_([a-z]{2})$")


def _unwrap_num(v: Any) -> str | None:
    if isinstance(v, dict) and len(v) == 1:
        v = next(iter(v.values()))
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = str(v).strip()
    return s if s.isdigit() else None


def image_refs(doc: dict, lang: str | None) -> tuple[list[list[str]], list[list[str]], list[str]]:
    """(ingredients refs, nutrition refs, uploaded imgids newest first) from both stored layouts:
    flat (images.ingredients_fr = {imgid, rev}, uploads under numeric keys; schema <= 1001) and
    1002+ (images.selected.ingredients.fr, images.uploaded.<imgid>)."""
    images = doc.get("images")
    if not isinstance(images, dict):
        return [], [], []
    sel: dict[str, dict[str, dict]] = {"ingredients": {}, "nutrition": {}}
    selected = images.get("selected")
    if isinstance(selected, dict):
        for t in ("ingredients", "nutrition"):
            if isinstance(selected.get(t), dict):
                for lc, ref in selected[t].items():
                    if isinstance(ref, dict):
                        sel[t][str(lc)] = ref
    uploaded: dict[str, int] = {}
    up = images.get("uploaded")
    if isinstance(up, dict):
        for k, ref in up.items():
            if str(k).isdigit():
                t = ref.get("uploaded_t") if isinstance(ref, dict) else None
                uploaded[str(k)] = int(_unwrap_num(t) or 0)
    for k, ref in images.items():
        k = str(k)
        m = _SEL_KEY.match(k)
        if m and isinstance(ref, dict) and m.group(2) not in sel[m.group(1)]:
            sel[m.group(1)][m.group(2)] = ref
        elif k.isdigit():
            t = ref.get("uploaded_t") if isinstance(ref, dict) else None
            uploaded.setdefault(k, int(_unwrap_num(t) or 0))
    order = [lang or "", "en", "fr", "ar"]

    def refs(t: str) -> list[list[str]]:
        out, seen = [], set()
        for lc in order + sorted(sel[t]):
            ref = sel[t].get(lc)
            if not ref:
                continue
            imgid, rev = _unwrap_num(ref.get("imgid")), _unwrap_num(ref.get("rev"))
            if imgid is None or imgid in seen:
                continue
            seen.add(imgid)
            out.append([imgid, rev or "", f"{t}_{lc}"])
        return out

    newest = sorted(uploaded, key=lambda i: (-uploaded[i], -int(i)))
    return refs("ingredients"), refs("nutrition"), newest


class CandidateCollector:
    """Fed every kept export line by build_mirror.load_source(); writes the two files at the end."""

    def __init__(self, out_dir: str, max_uploaded: int = MAX_UPLOADED):
        self.out_dir = out_dir
        self.max_uploaded = max_uploaded
        os.makedirs(out_dir, exist_ok=True)
        self.path = os.path.join(out_dir, CANDIDATES_NAME)
        self._fh = gzip.open(self.path, "wt", encoding="utf-8", compresslevel=6)
        self.vocab = {"beauty": Counter(), "food": Counter()}
        self.stats: dict[str, dict[str, int]] = {}

    def _stat(self, source: str, key: str, n: int = 1) -> None:
        self.stats.setdefault(source, {})
        self.stats[source][key] = self.stats[source].get(key, 0) + n

    def observe(self, doc: dict, source: str, row: dict) -> None:
        kind = KIND_OF_SOURCE.get(source)
        if kind is None:
            return
        has_ingr = bool(row.get("has_ingredients"))
        has_nutr = bool(row.get("has_nutrition"))
        if has_ingr:
            texts = [v for k, v in doc.items() if isinstance(k, str) and k.startswith("ingredients_text") and isinstance(v, str)
                     and not k.endswith(("_debug", "_with_allergens"))]
            c = self.vocab[kind]
            c.update(set(w for t in texts[:4] for w in norm_words(t[:8000])))
            if len(c) > VOCAB_PRUNE_AT:
                for w in [w for w, n in c.items() if n < 2]:
                    del c[w]
        need = []
        if not has_ingr:
            need.append("ingredients")
        no_nutrition_table = str(doc.get("no_nutrition_data") or "").lower() in ("on", "true", "1", "yes")
        if kind == "food" and not has_nutr and not no_nutrition_table:
            need.append("nutrition")
        if not need:
            return
        lang = doc.get("lang") if isinstance(doc.get("lang"), str) else (doc.get("lc") if isinstance(doc.get("lc"), str) else None)
        ing, nut, uploaded = image_refs(doc, lang)
        rec: dict[str, Any] = {"c": row["barcode"], "s": source, "k": kind, "need": [], "l": lang or ""}
        if "ingredients" in need:
            have = {r[0] for r in ing}
            extra = [[i, "", "uploaded"] for i in uploaded if i not in have][: self.max_uploaded]
            if ing or extra:
                rec["ing"] = ing + extra
                rec["need"].append("ingredients")
                self._stat(source, "ingredients_selected" if ing else "ingredients_uploaded_only")
        if "nutrition" in need and nut:
            rec["nut"] = nut
            rec["need"].append("nutrition")
            self._stat(source, "nutrition_selected")
        if not rec["need"]:
            self._stat(source, "missing_without_photo")
            return
        scans = doc.get("unique_scans_n")
        scans = _unwrap_num(scans)
        rec["scans"] = int(scans) if scans else 0
        self._stat(source, "candidates")
        self._fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")

    def finish(self) -> dict:
        self._fh.close()
        vocab = {"version": VOCAB_VERSION, "min_count": VOCAB_MIN_COUNT}
        for kind, c in self.vocab.items():
            vocab[kind] = sorted(w for w, n in c.items() if n >= VOCAB_MIN_COUNT[kind])
        vpath = os.path.join(self.out_dir, VOCAB_NAME)
        with gzip.open(vpath, "wt", encoding="utf-8", compresslevel=9) as f:
            json.dump(vocab, f, ensure_ascii=False, separators=(",", ":"))
        return {"candidates_file": CANDIDATES_NAME, "vocab_file": VOCAB_NAME, "stats": self.stats,
                "vocab_words": {k: len(vocab[k]) for k in ("beauty", "food")}}


def load_vocab(path: str | None) -> dict[str, set[str]]:
    if not path or not os.path.exists(path):
        return {"beauty": set(), "food": set()}
    with gzip.open(path, "rt", encoding="utf-8") as f:
        v = json.load(f)
    return {"beauty": set(v.get("beauty") or []), "food": set(v.get("food") or [])}
