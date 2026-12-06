# webfound — products found on the open web for barcodes Tellidar visitors scanned

Barcodes Tellidar visitors scanned that no open database has are copied hourly into `wanted.txt`
(workflow `wanted-sync`, from https://tellidar.com/data/ocr-wanted.txt). Then, in two steps:

1. A scheduled Claude task (hourly, :03) searches the web for each barcode and writes candidate page
   URLs (brand/manufacturer first, then retailers that print the label) to `candidates.jsonl`.
2. Workflow `webfound-fetch` opens those pages (robots.txt respected) and the Open Food Facts /
   Open Beauty Facts APIs, and keeps only short fact snippets in `snippets/<barcode>.json`:
   the ingredient-list section, nutrition-table lines, JSON-LD name/brand/GTIN, and whether the
   barcode itself appears on the page.
3. The next Claude run checks the snippets against strict same-product rules and records only
   facts (name, brand, ingredient or INCI list, nutrition table) with the source link in
   `records.jsonl`. Photos and marketing text are never copied.

Files
- `records.jsonl` — one JSON object per line, newest last:
  `{"barcode","kind":"food|beauty|petfood","name","brand","ingredients_text","lang",
    "nutriments_100g":{"energy-kcal","fat","saturated-fat","carbohydrates","sugars","fiber","proteins","salt"}|null,
    "nutrition_basis":"100g|100ml|serving","serving_size":"text"|null,"serving_qty_g":number|null,
    "source_url","source_title","found_at":"ISO-8601","confidence":"high|medium","notes"}`
- `misses.jsonl` — `{"barcode","checked_at","reason"}`; retried after 14 days.
- `wanted.txt` — barcodes to look up (one per line).
- `candidates.jsonl` — `{"barcode","urls":[...],"searched_at"}` from the search step.
- `snippets/<barcode>.json` — fact snippets from the fetch step (input for the next Claude run).
- `names.json` — name/brand Open Food Facts / Open Beauty Facts already have for each wanted
  barcode (ODbL), so the search step can search by brand + product name.

Shown on tellidar.com as "Found on the web, not checked by a person", always with the source link,
never sent to Open Food Facts automatically.
