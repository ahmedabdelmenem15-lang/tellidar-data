# Attribution and licence (ODbL)

This release contains a database derived from:

- **Open Food Facts**: https://world.openfoodfacts.org
- **Open Beauty Facts**: https://world.openbeautyfacts.org
- **Open Pet Food Facts**: https://world.openpetfoodfacts.org
- **Open Products Facts**: https://world.openproductsfacts.org

All four are published by the Open Food Facts association and its contributors.

> Contains data from Open Food Facts, Open Beauty Facts, Open Pet Food Facts and Open Products Facts, available under the Open Database License (ODbL).

## Licences

| What | Licence |
|---|---|
| The database (`tellidar-mirror.sqlite`, the `.gz` parts, the daily `patch-*.jsonl.gz` files) | **Open Database License (ODbL) v1.0**: https://opendatacommons.org/licenses/odbl/1-0/ |
| The individual contents (each product record) | **Database Contents License (DbCL) v1.0**: https://opendatacommons.org/licenses/dbcl/1-0/ |
| Product photos (not included: only links to `images.open*facts.org`) | Creative Commons Attribution-ShareAlike (CC BY-SA), as set by the projects. Trademarks and packaging designs belong to their owners. |

## How this database differs from the source exports

This is a "Derivative Database" under ODbL. Tellidar made these changes:

- **Kept only a subset of fields.** Names, brands, quantity, serving, categories, labels, ingredient text (main language, ar, en, fr), ingredient, additive, allergen and trace tags, a selection of nutrients per 100 g and per serving, NOVA group, Nutri-Score letter, completeness, countries, period after opening, main language, last-modified time, and front-image links built from the image revision.
- **Dropped some records.** Records without a valid 8–14 digit barcode are dropped. Records with no name, ingredients, nutrition or image are also dropped.
- **Converted newer schema versions.** Records stored in newer Product Opener schema versions (1002 images, 1003 nutrition, 1004 tags) are converted back to the classic field names.
- **Merged the four databases.** When the same barcode appears in more than one database, the most recently modified record is kept.
- **Added search columns.** Normalised search text (`fts_names`, `fts_brands`) and an SQLite FTS5 index were added.
- **Applied daily changes.** Daily patches apply the projects' official delta exports.

The build code is the `build/` folder of this repository. That code is not covered by ODbL. Re-running it on the public exports reproduces the database.

## USDA FoodData Central rows (source `usda`)

Rows whose `source` column is `usda` come from **USDA FoodData Central, Branded Foods** (the Global Branded Food Products Database), U.S. Department of Agriculture, Agricultural Research Service: https://fdc.nal.usda.gov

> Contains data from USDA FoodData Central (Branded Foods), U.S. Department of Agriculture, Agricultural Research Service, fdc.nal.usda.gov, public domain (CC0 1.0).

- **Licence of these records:** "USDA FoodData Central data are in the public domain and they are not copyrighted. They are published under CC0 1.0 Universal (CC0 1.0)." USDA asks, without requiring it, that users list FoodData Central as the source (https://fdc.nal.usda.gov/api-guide). Public-domain records may be included in an ODbL database; the merged database as a whole is published under the ODbL like the rest of this release.
- **What was taken:** the newest version of each GTIN (latest `publication_date`), from the twice-yearly Branded Foods CSV download (https://fdc.nal.usda.gov/download-datasets): description, brand name/owner, ingredient statement, serving size, package weight, market country, the dates, the FDC id, and these nutrients per 100 g (or per 100 ml), as USDA publishes them: energy (kcal, kJ), fat, saturated fat, carbohydrate, total sugars, fibre, protein, sodium (salt = sodium × 2.5). The values are what brand owners report on the label, converted by USDA to a 100 g/ml basis.
- **Only barcodes no Open Food Facts family database has.** When the same barcode (or its UPC-A/EAN-13 twin) is in one of the four databases, that record is kept and the USDA one is not added. A later daily patch for such a barcode replaces the USDA row.
- **Changes made:** barcodes normalised (leading zeros removed, padded to 13 digits; invalid check digits dropped); all-capital names and brands written in normal case; a few category words (drinks, water, cheese, oils, baby food, alcohol) mapped to Open Food Facts category tags because they decide how the nutrition score is computed; carbohydrate stored without dietary fibre when both are given (US "Total Carbohydrate" includes fibre; Open Food Facts and the EU count fibre separately); nutrients with two different amounts for one product, or impossible amounts (above 100 g per 100 g), dropped; records with only a name dropped. No images exist in this data.
- The code is `build/usda.py` (not covered by the ODbL).

### Open Food Facts rows completed with a USDA record

Since 22 December 2026 some rows with `source` = `off` also hold data of the same barcode from USDA FoodData Central (public domain, see above). Their payload has a `usda` object: the FDC id, the dates of the maker's record, why it was used (`kind`) and which parts came from it (`gave`). It is used when Open Food Facts had no ingredient list or no nutrition table (`fill`, `nutrition`), when the list there was a word for word copy of an older USDA record (`copy`), or when the maker's list changed after the label photo (`newer`). Everything else in the row is from Open Food Facts.

## If you reuse this database

Under ODbL you must:

1. **Attribute.** Keep the notice above and link to the projects and to the ODbL.
2. **Share alike.** Publish any database you derive from this one, if you use it publicly, under the ODbL.
3. **Keep it open.** Do not lock it behind technical restrictions without also offering an unrestricted copy.

## Auto-OCR files (`ocr-candidates.jsonl.gz`, `ocr-vocab.json.gz`, release `auto-ocr`)

- `ocr-candidates.jsonl.gz` and `ocr-vocab.json.gz` are derived from the same exports as the mirror: they list products that lack an ingredient list or nutrition table but have a photo of it, and the words that appear in ingredient lists typed by contributors. They are covered by the **ODbL** like the mirror.
- The `auto-ocr` release holds `tellidar-auto-ocr-<build>.sqlite.gz`: ingredient lists and nutrition values **read automatically from product photos** of Open Food Facts, Open Beauty Facts and Open Pet Food Facts. The text comes from the OCR results the projects publish with each photo (Google Cloud Vision JSON, on the image servers and in Open Food Facts' AWS open-data bucket `s3://openfoodfacts-images`), from Robotoff's `nutrient_extraction` predictions, or, when neither exists, from Tesseract run on the photo.
  - The photos are licensed by their contributors under **Creative Commons Attribution-ShareAlike 3.0** (https://creativecommons.org/licenses/by-sa/3.0/). The text read from them is shared under the same licence, and the database under the **ODbL**. Every row keeps a link to the photo it was read from (`image_url`).
  - **Nothing in it was checked by a person.** Tellidar shows it only to fill fields the open record lacks, labels it on every page, keeps those pages out of search engines, and never sends it back to the projects.
  - The code that produced it is `ocr/` in this repository (not covered by the ODbL).

> Ingredient lists and nutrition values read automatically from product photos of Open Food Facts, Open Beauty Facts and Open Pet Food Facts (CC BY-SA). Not checked by a person.
