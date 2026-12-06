# webfound — products found on the open web for barcodes Tellidar visitors scanned

Filled by a scheduled Claude task (hourly). For each barcode in
https://tellidar.com/data/ocr-wanted.txt that no open database has, the task searches the web,
opens the product's own page (brand/manufacturer first, then a retailer that shows the label),
and records only facts: name, brand, ingredient list (or INCI list for cosmetics) and the
nutrition table, with the source link. Photos and marketing text are never copied.

Files
- `records.jsonl` — one JSON object per line, newest last:
  `{"barcode","kind":"food|beauty|petfood","name","brand","ingredients_text","lang",
    "nutriments_100g":{"energy-kcal","fat","saturated-fat","carbohydrates","sugars","fiber","proteins","salt"}|null,
    "nutrition_basis":"100g|100ml|serving","serving_size":"text"|null,"serving_qty_g":number|null,
    "source_url","source_title","found_at":"ISO-8601","confidence":"high|medium","notes"}`
- `misses.jsonl` — `{"barcode","checked_at","reason"}`; retried after 14 days.

Shown on tellidar.com as "Found on the web, not checked by a person", always with the source link,
never sent to Open Food Facts automatically.
