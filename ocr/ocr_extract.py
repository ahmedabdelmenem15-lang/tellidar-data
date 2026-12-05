"""
Turn the OCR text of an Open Food Facts family pack photo into an ingredient list (cosmetics: INCI;
food: ingredients) or a per-100 g/ml nutrition table, with strict quality gates.

Pure functions, standard library only. Used by auto_ocr.py (GitHub Actions) and the tests.

  gcv_text(doc)                       Google Cloud Vision JSON (as published next to each OFF/OBF image)
                                      -> OcrText(text, lang, lang_conf, created_at)
  extract_ingredients(ocr, kind, ...) -> IngredientResult | Rejection
  extract_nutrition(text)             -> NutritionResult | Rejection   (port of app/public/assets/js/label.js)
  check_nutrition(values)             -> list of failed plausibility checks (empty = plausible)

Nothing here guesses: a section that does not pass every gate is rejected, never "repaired".
"""
from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable

# Bump when extraction or gates change: attempts made with an older version are retried.
EXTRACTOR_VERSION = 1

# --------------------------------------------------------------------------- OCR JSON


@dataclass
class OcrText:
    text: str
    lang: str | None = None
    lang_conf: float = 0.0
    created_at: int | None = None
    engine: str = "gcv"


def gcv_text(doc: Any) -> OcrText | None:
    """Full text of a Google Cloud Vision response as Open Food Facts stores it.

    Verified layouts (2026-12-06): images.openfoodfacts.org/.../1.json has top-level keys
    `responses` and `created_at`; images.openbeautyfacts.org/.../1.json has `responses` only. Each
    response has `fullTextAnnotation` {text, pages[].property.detectedLanguages[]} and
    `textAnnotations` (the first entry's `description` is the whole text, `locale` its language).
    """
    if not isinstance(doc, dict):
        return None
    resp = doc.get("responses")
    r0 = resp[0] if isinstance(resp, list) and resp and isinstance(resp[0], dict) else doc
    if not isinstance(r0, dict) or r0.get("error"):
        return None
    text, lang, conf = None, None, 0.0
    fta = r0.get("fullTextAnnotation")
    if isinstance(fta, dict) and isinstance(fta.get("text"), str):
        text = fta["text"]
        pages = fta.get("pages")
        if isinstance(pages, list) and pages and isinstance(pages[0], dict):
            langs = ((pages[0].get("property") or {}).get("detectedLanguages")) or []
            best = max((l for l in langs if isinstance(l, dict) and l.get("languageCode")),
                       key=lambda l: float(l.get("confidence") or 0), default=None)
            if best:
                lang, conf = str(best["languageCode"])[:2].lower(), float(best.get("confidence") or 0)
    ta = r0.get("textAnnotations")
    if text is None and isinstance(ta, list) and ta and isinstance(ta[0], dict) and isinstance(ta[0].get("description"), str):
        text = ta[0]["description"]
    if lang is None and isinstance(ta, list) and ta and isinstance(ta[0], dict) and isinstance(ta[0].get("locale"), str):
        lang = ta[0]["locale"][:2].lower() or None
    if not text or not text.strip():
        return None
    created = doc.get("created_at")
    created_t = int(created) if isinstance(created, (int, float)) and not isinstance(created, bool) else None
    return OcrText(text=text, lang=lang, lang_conf=conf, created_at=created_t, engine="gcv")


# --------------------------------------------------------------------------- vocabulary

_AR_MAP = {0x0640: None, 0x0622: 0x0627, 0x0623: 0x0627, 0x0625: 0x0627, 0x0671: 0x0627, 0x0649: 0x064A,
           0x06CC: 0x064A, 0x0629: 0x0647, 0x0624: 0x0648, 0x0626: 0x064A, 0x06A9: 0x0643}


_MARKS = re.compile("[\u0300-\u036f\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed]")  # Latin accents, Arabic harakat
_NON_LETTERS = re.compile(r"[\W\d_]+")


def norm_words(s: str) -> list[str]:
    """Lower-case words without accents/harakat (same idea as mirror_common.normalize_text), >= 3 letters.
    Regex-based (C speed): the weekly build runs it on every human-typed ingredient list."""
    s = unicodedata.normalize("NFKC", s).lower()
    s = unicodedata.normalize("NFD", s)
    s = _MARKS.sub("", s).translate(_AR_MAP)
    return [w for w in _NON_LETTERS.split(s) if len(w) >= 3]


# Common INCI / food words that are always known (the mined vocabulary is the main source; this
# keeps the gates usable when no vocabulary file is present, e.g. in tests or a first run).
BASE_WORDS = set("""
aqua water eau glycerin glycerine glycerol alcohol denat cetearyl cetyl stearyl stearic acid sodium potassium
laureth lauryl sulfate sulphate cocamidopropyl betaine coco glucoside decyl chloride parfum fragrance perfume
limonene linalool citral geraniol citronellol coumarin eugenol hexyl cinnamal benzyl salicylate benzoate
butylphenyl methylpropional isoeugenol farnesol amyl cinnamyl anise evernia prunastri furfuracea hydroxycitronellal
phenoxyethanol ethylhexylglycerin methylparaben propylparaben ethylparaben butylparaben paraben
methylisothiazolinone methylchloroisothiazolinone dmdm hydantoin imidazolidinyl urea diazolidinyl
dimethicone cyclopentasiloxane cyclohexasiloxane amodimethicone siloxane silica mica titanium dioxide
zinc oxide iron oxides tocopherol tocopheryl acetate retinyl palmitate ascorbic ascorbyl panthenol
allantoin bisabolol niacinamide hyaluronate hyaluronic lactic citric salicylic glycolic hydroxide
xanthan gum carbomer acrylates copolymer crosspolymer polymer polyquaternium guar hydroxypropyltrimonium
butylene propylene glycol pentylene caprylyl hexylene polyglyceryl peg ppg isopropyl myristate palmitate
caprylic capric triglyceride triglycerides isononyl isononanoate octyldodecanol ethylhexyl stearate
octocrylene avobenzone homosalate octinoxate oxybenzone methoxycinnamate butyl methoxydibenzoylmethane
bis ethylhexyloxyphenol methoxyphenyl triazine diethylamino hydroxybenzoyl hexyl benzoate drometrizole
trisiloxane tetrasodium disodium edta trisodium etidronate gluconate sorbate benzoic dehydroacetic
sorbic chlorphenesin hydroxyacetophenone lanolin paraffinum liquidum paraffin petrolatum mineral oil cera
microcristallina microcrystalline wax alba beeswax candelilla carnauba copernicia cerifera butyrospermum
parkii shea butter cocos nucifera coconut prunus amygdalus dulcis argania spinosa kernel simmondsia
chinensis jojoba seed olea europaea olive fruit helianthus annuus sunflower ricinus communis castor
aloe barbadensis leaf juice extract chamomilla recutita matricaria flower calendula officinalis rosmarinus
lavandula angustifolia citrus aurantium limon peel extract camellia sinensis vitis vinifera rosa
hydrolyzed protein keratin collagen elastin silk wheat amino acids arginine glycine serine urea lactate
magnesium aluminum aluminium calcium carbonate kaolin bentonite talc starch zea mays corn oryza sativa rice
behentrimonium cetrimonium steartrimonium distearoyldimonium quaternium cocamide mea dea tea
triethanolamine aminomethyl propanol ammonium hydroxyethylcellulose cellulose hydroxypropyl methylcellulose
polysorbate sorbitan oleate laurate stearate glyceryl isostearate ceteareth steareth laureth oleth
emulsifying cholesterol ceramide phytosphingosine squalane squalene caffeine menthol camphor eucalyptus
mentha piperita peppermint sodium chloride sulfite bisulfite metabisulfite thioglycolate resorcinol
phenylenediamine toluene diamine aminophenol hydrogen peroxide persulfate colorant
sugar salt milk skimmed powder flour wheat corn starch vegetable palm rapeseed sunflower soy soya lecithin
lecithins emulsifier emulsifiers flavouring flavourings flavoring flavorings natural flavour flavor cocoa mass
hazelnuts hazelnut almonds peanuts eggs egg yeast barley malt oats glucose syrup fructose dextrose maltodextrin
whey lactose butter cream cheese ferments rennet acidity regulator preservative antioxidant stabiliser stabilizer
thickener colour color caramel paprika turmeric vinegar tomato onion garlic pepper spices herbs water
sucre farine huile lait poudre beurre oeufs sel arôme arome amidon blé mais colza tournesol noisettes cacao
zucker weizenmehl wasser salz milchpulver pflanzliches fett aroma stärke zutaten
azúcar harina aceite leche agua sal zucchero farina olio latte acqua sale
سكر ملح حليب ماء زيت دقيق قمح نشا مستحلب ليسيثين صويا نكهة طبيعية منكهات مواد حافظة ملون كاكاو
""".split())


def vocab_known(word: str, vocab: set[str]) -> bool:
    return word in vocab or word in BASE_WORDS


# --------------------------------------------------------------------------- section finding

# Marker -> language. Order matters only for display; all markers are searched.
MARKERS: list[tuple[str, str]] = [
    ("en", r"ingredients?|ingredient list|inci"),   # before fr: unaccented "Ingredients" is tried as English first
    ("fr", r"ingr[ée]dients?"),
    ("de", r"zutaten|inhaltsstoffe|bestandteile"),
    ("es", r"ingredientes"),
    ("it", r"ingredienti"),
    ("nl", r"ingredi[ëe]nten"),
    ("pl", r"sk[łl]adniki"),
    ("sv", r"ingredienser"),
    ("tr", r"i̇çindekiler|içindekiler"),
    ("ru", r"состав"),
    ("fr", r"composition"),
    ("ar", r"(?:ال)?مكو[ّ]?نات|المحتويات|التركيب[ةه]?|المواد المكونة"),
]
_MARKER_RE = re.compile(
    r"(?<![\w])(" + "|".join(f"(?P<m{i}>{rx})" for i, (_, rx) in enumerate(MARKERS)) + r")(?![\w])\s*(?:\([^)]{0,30}\))?\s*[:：/\-–.]?",
    re.IGNORECASE)

# What ends an ingredient list (case-insensitive, matched at a word start).
_COMMON_STOP = [
    r"may contain", r"peut contenir", r"kann (?:spuren )?enthalten", r"puede contener", r"pu[òo] contenere",
    r"best before", r"use by", r"à consommer", r"a consommer", r"mindestens haltbar", r"consumir preferentemente",
    r"net (?:wt|weight|content)", r"poids net", r"nettogewicht", r"contenu net",
    r"made in", r"fabriqu[ée] (?:en|par)", r"hergestellt", r"produced (?:in|by)", r"distributed by", r"distribu[ée] par",
    r"manufactured (?:by|for)", r"imported by", r"import[ée] par",
    r"www\.", r"http", r"@", r"customer (?:service|care)", r"service consommateurs?",
    r"صنع في", r"إنتاج", r"انتاج", r"تاريخ", r"يحفظ", r"الوزن الصافي",
]
_FOOD_STOP = _COMMON_STOP + [
    r"allerg", r"contains\s*:", r"contient\s*:", r"enth[äa]lt\s*:", r"nutrition", r"valeurs? nutritionnelles?", r"n[äa]hrwert", r"informaci[óo]n nutricional",
    r"valori nutrizionali", r"voedingswaarde", r"energy\b", r"[ée]nergie\b", r"store in", r"keep in", r"à conserver",
    r"a conserver", r"conserver", r"trocken lagern", r"k[üu]hl", r"storage", r"once opened", r"apr[èe]s ouverture",
    r"القيمة الغذائية", r"المعلومات الغذائية", r"الطاقة", r"قد يحتوي", r"يحتوي على",
]
_BEAUTY_STOP = _COMMON_STOP + [
    r"warnings?", r"precautions?", r"caution", r"attention", r"avertissements?", r"pr[ée]cautions? d'emploi",
    r"directions", r"how to use", r"mode d'emploi", r"conseils? d'utilisation", r"anwendung", r"modo de (?:uso|empleo)",
    r"modo d'uso", r"for external use", r"usage externe", r"keep out of", r"tenir hors", r"außerhalb der reichweite",
    r"avoid contact", r"[ée]viter le contact", r"apply ", r"appliquer", r"pao\b", r"lot\b", r"batch\b",
    r"تحذير", r"طريقة الاستخدام", r"للاستعمال الخارجي",
]
_STOP_RE = {
    "food": re.compile(r"(?<![\w])(?:" + "|".join(_FOOD_STOP) + r")", re.IGNORECASE),
    "beauty": re.compile(r"(?<![\w])(?:" + "|".join(_BEAUTY_STOP) + r")", re.IGNORECASE),
}

# Small stop-word sets to tell the language of a section (used with the marker language).
_LANG_HINTS = {
    "en": {"and", "with", "of", "from", "sugar", "water", "salt", "milk", "flour", "oil", "natural", "flavouring", "flavoring"},
    "fr": {"et", "de", "du", "des", "sucre", "eau", "sel", "lait", "farine", "huile", "arôme", "arome", "poudre", "végétale", "vegetale"},
    "de": {"und", "mit", "zucker", "wasser", "salz", "milch", "weizenmehl", "pflanzliches", "aroma", "säuerungsmittel"},
    "es": {"y", "con", "azúcar", "azucar", "agua", "sal", "leche", "harina", "aceite", "aroma"},
    "it": {"e", "con", "zucchero", "acqua", "sale", "latte", "farina", "olio", "aromi"},
    "nl": {"en", "met", "suiker", "water", "zout", "melk", "tarwebloem", "plantaardige"},
}


def _lang_of(text: str, marker_lang: str | None) -> str | None:
    ar = len(re.findall(r"[\u0600-\u06FF]", text))
    lat = len(re.findall(r"[A-Za-z\u00C0-\u00FF]", text))
    if ar and ar >= lat:
        return "ar"
    if marker_lang == "ar":
        marker_lang = None  # Arabic heading over a Latin list (common on imported packs)
    words = re.findall(r"[a-zà-ÿäöüß]+", text.lower())
    if not words:
        return marker_lang
    best, best_n = marker_lang, 0
    for lc, hints in _LANG_HINTS.items():
        n = sum(1 for w in words if w in hints)
        if n > best_n:
            best, best_n = lc, n
    if marker_lang and marker_lang in _LANG_HINTS:
        own = sum(1 for w in words if w in _LANG_HINTS[marker_lang])
        if own >= best_n:  # ties go to the marker's language
            return marker_lang
    return best


def _cut_sentence(s: str, kind: str) -> str:
    """Cut at the first real sentence end ('. ' + a word), keeping 'C.I. 77891', '0.5 %', 'e.g.'."""
    for m in re.finditer(r"\.(?=\s+\S)|\.$", s):
        before = s[max(0, m.start() - 4):m.start()]
        after = s[m.end():m.end() + 8]
        if re.search(r"(?:^|[\s(,])(?:c\.i|ci|e\.g|i\.e|n\.o|approx|min|max|env|ca|inc|ltd|co|nr|no|vit)$", before, re.I):
            continue
        if re.search(r"\d$", before) and re.match(r"\s*\d", after):
            continue
        if re.match(r"\s*(?:i\.|ci\b|\d)", after, re.I) and kind == "beauty":
            continue
        return s[:m.start()]
    return s


def _clean(s: str) -> str:
    s = re.sub(r"(\w)[-­]\s*\n\s*(\w)", r"\1\2", s)   # hyphenated line breaks
    s = re.sub(r"\s*\n\s*", " ", s)
    s = s.replace("•", ",").replace("·", ",").replace("|", " ")
    s = re.sub(r"\s+([,;:)\]])", r"\1", s)
    s = re.sub(r"([(\[])\s+", r"\1", s)
    s = re.sub(r",\s*,+", ",", s)
    s = re.sub(r"\s{2,}", " ", s)
    return s.strip(" \t:;,.-–*_").strip()


@dataclass
class Section:
    text: str
    lang: str | None
    marker: bool
    start: int


def find_sections(text: str, kind: str) -> list[Section]:
    """Every candidate ingredient section in an OCR text (one per marker; packs often repeat the list per language)."""
    out: list[Section] = []
    matches = list(_MARKER_RE.finditer(text))
    for i, m in enumerate(matches):
        marker_lang = next((MARKERS[j][0] for j in range(len(MARKERS)) if m.group(f"m{j}")), None)
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        chunk = text[start:min(end, start + 4000)]
        stop = _STOP_RE[kind].search(chunk)
        if stop:
            chunk = chunk[:stop.start()]
        chunk = _cut_sentence(_clean(chunk), kind)
        chunk = _clean(chunk)
        if chunk:
            out.append(Section(chunk, _lang_of(chunk, marker_lang), True, m.start()))
    if not out and kind == "beauty":
        # INCI lists without a heading almost always start with Aqua / Water / Eau.
        m = re.search(r"(?<![\w])(aqua|water|eau)\b\s*(?:\([^)]{0,30}\))?\s*[,/]", text, re.IGNORECASE)
        if m:
            chunk = text[m.start():m.start() + 4000]
            stop = _STOP_RE[kind].search(chunk)
            if stop:
                chunk = chunk[:stop.start()]
            chunk = _clean(_cut_sentence(_clean(chunk), kind))
            if chunk:
                out.append(Section(chunk, "en", False, m.start()))
    return out


# --------------------------------------------------------------------------- gates


@dataclass
class IngredientResult:
    text: str
    lang: str | None
    confidence: float
    metrics: dict = field(default_factory=dict)
    ok: bool = True


@dataclass
class Rejection:
    reason: str
    metrics: dict = field(default_factory=dict)
    ok: bool = False


def split_items(text: str) -> list[str]:
    """Same split as CosmeticKb::splitInci (commas/semicolons/bullets outside brackets)."""
    parts = re.split(r"\s*[,;•·\u060C\u061B]\s*(?![^()]*\))", text)
    out = []
    for p in parts:
        p = re.sub(r"\s*\([^)]*\)\s*", " ", p).strip(" .\t\n\r*")
        if p and len(p) <= 120:
            out.append(p)
    return out


GATES = {
    # min chars, min items, word-known ratio, item-known ratio, max digit share, min confidence
    "beauty": {"min_chars": 25, "min_items": 4, "word_ratio": 0.85, "item_ratio": 0.75, "max_digits": 0.15, "min_conf": 0.80},
    "food": {"min_chars": 12, "min_items": 2, "word_ratio": 0.80, "item_ratio": 0.70, "max_digits": 0.25, "min_conf": 0.80},
}
MAX_CHARS = 3500
_E_CODE = re.compile(r"^(?:e|ins)\d{3,4}[a-z]{0,4}$", re.I)


def gate(section: Section, kind: str, vocab: set[str], engine: str = "gcv") -> IngredientResult | Rejection:
    g = GATES[kind]
    t = section.text
    metrics: dict[str, Any] = {"chars": len(t)}
    if len(t) < g["min_chars"]:
        return Rejection("too_short", metrics)
    if len(t) > MAX_CHARS:
        return Rejection("too_long", metrics)
    nonspace = [c for c in t if not c.isspace()]
    letters = sum(1 for c in nonspace if c.isalpha())
    digits = sum(1 for c in nonspace if c.isdigit())
    metrics["letter_share"] = round(letters / max(1, len(nonspace)), 3)
    metrics["digit_share"] = round(digits / max(1, len(nonspace)), 3)
    if metrics["letter_share"] < 0.6:
        return Rejection("garbage_symbols", metrics)
    if metrics["digit_share"] > g["max_digits"]:
        return Rejection("too_many_digits", metrics)
    if re.search(r"\S{41,}", t):
        return Rejection("run_on_token", metrics)
    items = split_items(t)
    metrics["items"] = len(items)
    if len(items) < g["min_items"]:
        return Rejection("too_few_items", metrics)
    words_total, words_known, items_known = 0, 0, 0
    for it in items:
        ws = norm_words(it)
        if not ws:
            # "CI 77891", "E330", "2%": codes count as known when they look like codes
            if re.fullmatch(r"(?:ci\s*\d{5}|e\s?\d{3,4}[a-z]?|\d+(?:[.,]\d+)?\s*%)", it.strip(), re.I):
                items_known += 1
            continue
        k = sum(1 for w in ws if vocab_known(w, vocab) or _E_CODE.match(w))
        words_total += len(ws)
        words_known += k
        if k == len(ws):
            items_known += 1
    if words_total == 0:
        return Rejection("no_words", metrics)
    wr = words_known / words_total
    ir = items_known / len(items)
    metrics["word_ratio"] = round(wr, 3)
    metrics["item_ratio"] = round(ir, 3)
    if wr < g["word_ratio"]:
        return Rejection("unknown_words", metrics)
    if ir < g["item_ratio"]:
        return Rejection("unknown_items", metrics)
    if kind == "beauty" and re.search(r"[\u0600-\u06FF]", t):
        # INCI names are Latin; an Arabic-script transliteration cannot be matched to the cosmetics
        # knowledge base (and CosmeticKb::splitInci does not split on the Arabic comma).
        return Rejection("arabic_script_inci", metrics)
    conf = 0.55 * wr + 0.30 * ir + (0.15 if section.marker else 0.05)
    if engine == "tesseract":
        conf -= 0.05
    conf = round(min(0.99, conf), 3)
    metrics["confidence"] = conf
    if conf < g["min_conf"]:
        return Rejection("low_confidence", metrics)
    return IngredientResult(t, section.lang, conf, metrics)


LANG_PREF = ["en", "fr", "ar"]


def extract_ingredients(ocr: OcrText, kind: str, vocab: set[str], product_lang: str | None = None) -> IngredientResult | Rejection:
    """Best passing section: the product's language first (if ar/en/fr), then en, fr, ar, then the best score."""
    if kind not in GATES:
        return Rejection("bad_kind")
    sections = find_sections(ocr.text, kind)
    if not sections:
        return Rejection("no_section")
    results: list[IngredientResult] = []
    last: Rejection | None = None
    for s in sections:
        r = gate(s, kind, vocab, ocr.engine)
        if isinstance(r, IngredientResult):
            results.append(r)
        else:
            last = r
    if not results:
        return last or Rejection("no_section")
    order = ([product_lang] if product_lang in LANG_PREF else []) + LANG_PREF
    for lc in order:
        for r in results:
            if r.lang == lc:
                return r
    return max(results, key=lambda r: r.confidence)


# --------------------------------------------------------------------------- nutrition
# Python port of readNutrition() in app/public/assets/js/label.js (same rules, kept in step by
# tests/test_ocr.py::test_nutrition_parity_with_label_js, which runs the JS with node).

_NUM_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(kj|kcal|mg|mcg|µg|ml|g|%|مجم|ملغ|ملجم|جم|غ|مل)?")
_SKIP = re.compile(r"(cholesterol|trans\b|trans fat|added sugar|incl\.? |includes|vitamin|calcium|iron|potassium|% ?dv\b|servings? per container|per container|polyunsat|monounsat|cholest|كوليسترول)")
_PER100 = re.compile(r"(?:per|pour|pro|je|par|لكل|في)\s*100\s*(?:g|ml|gr|جم|مل|غ|غرام|جرام)")
_SERVING_HDR = re.compile(r"(per serving|per portion|par portion|pro portion|amount per serving|serving size|per \d[\d/.]*\s*[a-z]+|pour \d|لكل حصة|للحصة|حصة)")


def _to_ascii(s: str) -> str:
    s = re.sub(r"[٠-٩]", lambda m: str(ord(m.group(0)) - 0x660), s)
    s = re.sub(r"[۰-۹]", lambda m: str(ord(m.group(0)) - 0x6F0), s)
    return s.replace("٫", ".")


def _tokens(line: str) -> list[tuple[float, str]]:
    out = []
    for m in _NUM_RE.finditer(line):
        if m.group(2) == "%":
            continue
        out.append((float(m.group(1)), m.group(2) or ""))
    return out


def _grams(t: tuple[float, str] | None) -> float | None:
    if t is None:
        return None
    v, u = t
    if u in ("mg", "مجم", "ملغ", "ملجم"):
        return v / 1000
    if u in ("mcg", "µg"):
        return v / 1e6
    return v


def _serving_size(text: str) -> tuple[float, str] | None:
    res = [
        r"serving size[^\n]*?\(\s*(\d+(?:\.\d+)?)\s*(g|ml)\s*\)",
        r"serving size[^\n]*?(\d+(?:\.\d+)?)\s*(g|ml)\b",
        r"(?:per|pour|par|pro)\s+(?!100\s*(?:g|ml))[^\n(]{0,40}\(\s*(\d+(?:\.\d+)?)\s*(g|ml)\s*\)",
        r"(?:portion|serving|حصة)[^\n\d]{0,15}[:=]?\s*(\d+(?:\.\d+)?)\s*(g|ml|جم|مل)\b",
    ]
    for rx in res:
        m = re.search(rx, text)
        if m and float(m.group(1)) > 0:
            return float(m.group(1)), ("ml" if re.search(r"ml|مل", m.group(2)) else "g")
    return None


def _round(k: str, v: float) -> float:
    d = 1 if k in ("energy_kj", "energy_kcal") else 3
    f = 10 ** d
    # JS Math.round: half up
    return math.floor(v * f + 0.5) / f


def convert_serving(per_serving: dict, qty: float) -> dict:
    if not qty > 0:
        return {}
    return {k: _round(k, v * 100 / qty) for k, v in per_serving.items()}


def read_nutrition(text: str) -> dict:
    t = _to_ascii(text).lower()
    t = re.sub(r"(\d),(\d)", r"\1.\2", t)
    t = re.sub(r"(\s|^)o(g|mg)\b", r"\g<1>0\2", t)
    lines = re.split(r"\n+", t)
    has_per100 = bool(_PER100.search(t))
    serving = _serving_size(t)
    us_style = bool(re.search(r"nutrition facts|valeur nutritive|amount per serving|% ?daily value|serving size", t)) or bool(re.search(r"(^|\n)\s*calories\b", t))
    basis = "100" if has_per100 else ("serving" if (us_style or _SERVING_HDR.search(t)) else "100")
    col = 0
    for l in lines:
        a = _PER100.search(l)
        b = re.search(r"(per serving|per portion|par portion|pro portion|portion|serving|حصة)", l)
        if a and b:
            col = 0 if a.start() < b.start() else 1
    vals: dict[str, float] = {}

    def pick(lst):
        if not lst:
            return None
        return lst[min(col, len(lst) - 1)] if basis == "100" else lst[0]

    def setv(k, v):
        if v is not None and not (isinstance(v, float) and math.isnan(v)) and k not in vals:
            vals[k] = v

    def after(line, rx):
        m = re.search(rx, line)
        return line[m.end():] if m else line

    for line in lines:
        l = re.sub(r"\s*\+\s*trans\b.*$", "", line.strip())
        l = re.sub(r"%?\s*(daily value|valeur quotidienne|valeur nutritive quotidienne).*$", "", l).strip()
        if not l or _SKIP.search(l):
            continue
        tk = _tokens(l)
        kj = [x for x in tk if x[1] == "kj"]
        kcal = [x for x in tk if x[1] == "kcal"]
        if kj:
            setv("energy_kj", pick(kj)[0])
        if kcal:
            setv("energy_kcal", pick(kcal)[0])
        if re.search(r"كيلو ?جول", l) and "energy_kj" not in vals:
            a1 = _tokens(after(l, r"(الطاقة|طاقة)"))
            if a1:
                setv("energy_kj", pick(a1)[0])
        if re.search(r"(كيلو ?كالوري|سعر ?حراري|سعرات)", l) and "energy_kcal" not in vals:
            a2 = _tokens(l)
            if a2:
                setv("energy_kcal", pick(a2)[0])
        if re.match(r"calories\b", l) and "from fat" not in l and not kcal:
            c = _tokens(after(l, r"^calories"))
            if c:
                setv("energy_kcal", c[0][0])
            continue

        def grab(rx):
            x = _tokens(after(l, rx))
            return _grams(pick(x)) if x else None

        if re.search(r"(^|\s|\b)(saturated|saturates|saturés|saturées|satur[ée]s|gesättigt|مشبع)", l) and "unsaturat" not in l:
            setv("saturated_fat", grab(r"(saturated fat|saturated|saturates|satur[ée]s|gesättigte fettsäuren|مشبعة|مشبع)"))
            continue
        if re.search(r"(carbohydrate|glucides|kohlenhydrate|كربوهيدرات|نشويات)", l):
            setv("carbohydrates", grab(r"(total carbohydrates?|carbohydrates?|glucides|kohlenhydrate|كربوهيدرات|نشويات)"))
            continue
        if re.search(r"(sugars?|sucres|zucker|سكريات)", l):
            setv("sugars", grab(r"(total sugars|sugars?|sucres|zucker|سكريات)"))
            continue
        if re.search(r"(fibre|fiber|fibres|ballaststoffe|ألياف|الياف)", l):
            setv("fiber", grab(r"(dietary fiber|dietary fibre|fibres?|fiber|ballaststoffe|ألياف|الياف)"))
            continue
        if re.search(r"(protein|prot[ée]ines|eiweiß|بروتين)", l):
            setv("proteins", grab(r"(proteins?|prot[ée]ines|eiweiß|بروتين)"))
            continue
        if re.search(r"(^|\s)(salt|sel|salz|ملح)(\s|:|$|\d)", l):
            setv("salt", grab(r"(salt|sel|salz|ملح)"))
            continue
        if re.search(r"(sodium|صوديوم)", l):
            sd = _tokens(after(l, r"(sodium|صوديوم)"))
            if sd:
                sv = pick(sd)
                setv("_sodium", _grams(sv) if sv[1] else (sv[0] / 1000 if basis == "serving" else sv[0]))
            continue
        if re.search(r"(^|\s)(fat|total fat|mati[èe]res grasses|lipides|fett|دهون)", l):
            setv("fat", grab(r"(total fat|fat|mati[èe]res grasses|lipides|fett|دهون)"))
    if "salt" not in vals and "_sodium" in vals:
        vals["salt"] = _round("salt", vals["_sodium"] * 2.5) if basis == "100" else vals["_sodium"] * 2.5
    vals.pop("_sodium", None)
    if basis == "100":
        return {"basis": "100", "serving": serving, "values": vals, "perServing": None, "needsServing": False}
    shown = {k: _round(k, v) for k, v in vals.items()}
    return {"basis": "serving", "serving": serving, "perServing": shown,
            "values": convert_serving(vals, serving[0]) if serving else {},
            "needsServing": (not serving) and bool(vals)}


# Ranges of app/src/Data/UserProducts.php NUTRIENTS (per 100 g/ml).
RANGES = {"energy_kj": (0, 3800), "energy_kcal": (0, 900), "fat": (0, 100), "saturated_fat": (0, 100),
          "carbohydrates": (0, 100), "sugars": (0, 100), "proteins": (0, 100), "salt": (0, 100), "fiber": (0, 100)}
CORE = ["fat", "saturated_fat", "carbohydrates", "sugars", "proteins", "salt"]


def check_nutrition(v: dict) -> list[str]:
    """Plausibility of a complete per-100 table; returns the failed checks (empty = plausible)."""
    fails = []
    if "energy_kj" not in v and "energy_kcal" not in v:
        fails.append("no_energy")
    for k in CORE:
        if k not in v:
            fails.append("missing_" + k)
    if fails:
        return fails
    for k, (lo, hi) in RANGES.items():
        if k in v and not (lo <= v[k] <= hi):
            fails.append("range_" + k)
    if v["saturated_fat"] > v["fat"] + 0.1:
        fails.append("sat_gt_fat")
    if v["sugars"] > v["carbohydrates"] + 0.1:
        fails.append("sugars_gt_carbs")
    if v["fat"] + v["carbohydrates"] + v["proteins"] + v["salt"] + v.get("fiber", 0) > 105:
        fails.append("mass_over_100")
    kj = v.get("energy_kj")
    kcal = v.get("energy_kcal")
    if kj is not None and kcal is not None and kcal > 0 and not (3.9 <= kj / kcal <= 4.5):
        fails.append("kj_kcal_mismatch")
    declared = kj if kj is not None else kcal * 4.184
    computed = 37 * v["fat"] + 17 * v["carbohydrates"] + 17 * v["proteins"] + 8 * v.get("fiber", 0)
    # Polyols/alcohol/organic acids are not in the formula: allow 20 % (or 80 kJ) either way.
    if abs(declared - computed) > max(80.0, 0.20 * max(declared, computed)):
        fails.append("energy_vs_macros")
    return fails


@dataclass
class NutritionResult:
    values: dict
    basis: str
    serving_qty: float | None
    confidence: float
    ok: bool = True


def extract_nutrition(text: str, engine: str = "gcv") -> NutritionResult | Rejection:
    r = read_nutrition(text)
    if r["basis"] == "serving" and not r["serving"]:
        return Rejection("per_serving_without_size")
    v = {k: x for k, x in r["values"].items() if k in RANGES}
    fails = check_nutrition(v)
    if fails:
        return Rejection("implausible:" + ",".join(fails[:4]), {"values": v})
    conf = 0.9 if r["basis"] == "100" else 0.82
    if "fiber" not in v:
        conf -= 0.02
    if engine == "tesseract":
        conf -= 0.05
    return NutritionResult(v, r["basis"], r["serving"][0] if r["serving"] else None, round(conf, 3))


# --------------------------------------------------------------------------- Robotoff nutrient_extraction

_ROBOTOFF_KEYS = {"energy-kj": "energy_kj", "energy-kcal": "energy_kcal", "fat": "fat", "saturated-fat": "saturated_fat",
                  "carbohydrates": "carbohydrates", "sugars": "sugars", "proteins": "proteins", "salt": "salt",
                  "sodium": "_sodium", "fiber": "fiber"}


def robotoff_nutrition(pred: Any) -> NutritionResult | Rejection:
    """Values of one Robotoff `nutrient_extraction` prediction (docs: entities such as "energy-kcal_100g",
    each with value/unit/score). Layout not verified live: dict or list forms are both accepted."""
    data = pred.get("data") if isinstance(pred, dict) else None
    nutrients = (data or {}).get("nutrients") if isinstance(data, dict) else None
    if isinstance(nutrients, list):
        nutrients = {str(e.get("entity")): e for e in nutrients if isinstance(e, dict) and e.get("entity")}
    if not isinstance(nutrients, dict):
        return Rejection("robotoff_no_nutrients")
    v: dict[str, float] = {}
    for ent, e in nutrients.items():
        m = re.match(r"^([a-z-]+)_100g$", str(ent))
        if not m or m.group(1) not in _ROBOTOFF_KEYS or not isinstance(e, dict):
            continue
        try:
            val = float(str(e.get("value")).replace(",", "."))
        except (TypeError, ValueError):
            continue
        unit = str(e.get("unit") or "").lower()
        k = _ROBOTOFF_KEYS[m.group(1)]
        if unit == "mg":
            val /= 1000
        elif unit in ("µg", "mcg"):
            val /= 1e6
        v[k] = val
    if "salt" not in v and "_sodium" in v:
        v["salt"] = round(v["_sodium"] * 2.5, 3)
    v.pop("_sodium", None)
    fails = check_nutrition(v)
    if fails:
        return Rejection("implausible:" + ",".join(fails[:4]), {"values": v})
    return NutritionResult(v, "100", None, 0.9)


def iter_words(texts: Iterable[str]) -> Iterable[str]:
    for t in texts:
        yield from norm_words(t)
