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
