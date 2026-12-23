# tellidar-data: a local copy of the Open Food Facts family for Tellidar

[Tellidar](https://tellidar.com) is a free label checker for food and cosmetics: scan a barcode or paste an ingredient list, no app and no sign-up. This repository holds the machinery behind it.
Looking for the results? They are on the site, each with its method and a file to download:

- [Which US foods dropped Red 40 and the other synthetic dyes](https://tellidar.com/en/food-dyes)
- [Old and new recipe of 9,694 US products](https://tellidar.com/en/recipe-changes)
- [The first US definition of ultra-processed food, tried on 532,860 ingredient lists](https://tellidar.com/en/ultra-processed)
- [US products that named one of the four additives California bans in 2027](https://tellidar.com/en/california)
- [383 food additives on halal lists](https://tellidar.com/en/halal/e-numbers)

Tellidar looks products up on Open Food Facts (OFF) from its server. Every visitor shares one Hostinger IP, which OFF limits to 15 product reads and 10 searches per minute. OFF asks apps that need more to download the exports and sync with the daily delta files (https://openfoodfacts.github.io/openfoodfacts-server/api/).

This folder does that at zero cost:

```
GitHub Actions (public repo, free runner)                 Hostinger (cron, PHP 8.3)
-----------------------------------------                 --------------------------
weekly  build/build_mirror.py                             server/import.php, every 15 min
  4 JSONL exports --stream--> tellidar-mirror.sqlite        reads releases/latest/download/index.json
  -> integrity check -> row-count guard                     new build: download parts (resumable,
  -> parts (each a gzip file < 1.9 GiB) + manifest           sha256) -> next.sqlite -> verify -> rename()
  -> GitHub Release "mirror-<build>" (latest)              new patch: upsert in 2,000-row transactions
daily   build/delta.py                                     storage/off_mirror.sqlite  <-- app's MirrorSource
  official delta files -> patch-<build>-<seq>.jsonl.gz
  -> added to the latest release, index.json replaced
```

| Path | What |
|---|---|
| `build/mirror_common.py` | Shared code: record normalisation (same fields and derived columns as the app), Arabic search normaliser, SQLite schema, streaming reader |
| `build/build_mirror.py` | Weekly full build, guards, split into parts, manifest |
| `build/delta.py` | Daily patch from the delta exports |
| `.github/workflows/mirror.yml` | Schedules (weekly full, daily delta), release publishing, pruning |
| `server/import.php` + `server/README.md` | Hostinger cron importer and its exact setup |
| `integration/MirrorSource.php`, `integration/app-integration.patch`, `INTEGRATION.md` | The small app change (for the app engineer) |
| `tests/` | End-to-end tests on synthetic exports (`python3 tests/test_mirror.py`) and a scale benchmark |
| `build/usda.py` | Optional source `usda`: USDA FoodData Central Branded Foods (CC0). Barcodes the OFF family lacks get a row of their own. Rows of Open Food Facts are completed with the maker's newest record: a missing ingredient list or nutrition table, a list that is a copy of an older USDA record, a list older than the maker's change; the payload key `usda` says what came from there (`gave`), and `usda-refresh.jsonl.gz` lets the daily patch repeat it. `resolve` / `download` commands for the workflow |
| `.github/workflows/usda-raw.yml` | Every version of the US labels (`branded_food.csv`, `food.csv`, a few nutrients) as release `usda-raw-<date>`, to study how labels change |
| `ATTRIBUTION.md` | ODbL notice, shipped in every release (also covers the auto-OCR files and the USDA rows) |
| `ocr/` + `.github/workflows/auto-ocr.yml` + `server/import-ocr.php` | Auto-OCR: ingredient lists / nutrition tables read from open pack photos for products that lack them (labelled "not checked by a person"), release `auto-ocr`. See `docs/AUTO_OCR.md` in the main project |

## Licence obligations (read before publishing)

The source data is under the **ODbL 1.0** (database) and **DbCL 1.0** (contents). Product photos are CC BY-SA and only linked, never copied. See https://world.openfoodfacts.org/terms-of-use and https://opendatacommons.org/licenses/odbl/1-0/.

What that means for this repository and for Tellidar:

1. **The mirror is a Derivative Database.** It filters fields, drops records, converts schemas, merges four databases and adds search columns. Tellidar uses it publicly, because product pages are "Produced Works" made from it, so ODbL section 4.4 (share-alike) and section 4.6 (access) apply.
2. **Share-alike and access are met by publishing the derived database itself.**
   - Every weekly build and every daily patch is a public GitHub Release asset, under the ODbL, with `ATTRIBUTION.md`.
   - Anyone can download exactly the database Tellidar uses.
   - **The repository must therefore stay public**, and the releases must not be deleted while they are the version in use. The workflow keeps the last 3 builds.
3. **Attribution (sections 4.2 and 4.3).** The release notes, `ATTRIBUTION.md` and the manifest carry the notice "Contains data from Open Food Facts, Open Beauty Facts, Open Pet Food Facts and Open Products Facts, available under the Open Database License (ODbL)."
   - On the site, the footer and About page must show the same notice with links. OFF also asks for clickable links in the interface.
   - If OPF or OPFF products are shown, their names must be added to the footer and About page (see `INTEGRATION.md`).
   - The About page should link to this repository's Releases, as "the database we use, under the ODbL".
4. **Tellidar's own data stays separate.** Scores, the knowledge base and editorial text live in the app's `tl_*` tables and are never written into the mirror, so they are not part of the derivative. User-submitted product data that Tellidar merges with OFF data is a different matter: it must be shared under the ODbL, either by sending it to OFF or by publishing an alterations file (`docs/COVERAGE_RESEARCH.md` §3).
5. **The build code** (Python and PHP) is not covered by the ODbL. It is Tellidar's own code.

This is a summary for planning, not legal advice.

## Verified facts this design relies on (checked 2026-12-05)

- **Export URLs.** Each project's `/data` page lists its JSONL export and its delta index:
  - OFF: `https://static.openfoodfacts.org/data/openfoodfacts-products.jsonl.gz` and `.../data/delta/index.txt`
  - OBF: `https://static.openbeautyfacts.org/data/openbeautyfacts-products.jsonl.gz`
  - OPFF: `https://static.openpetfoodfacts.org/data/openpetfoodfacts-products.jsonl.gz`
  - OPF: `https://static.openproductsfacts.org/data/openproductsfacts-products.jsonl.gz`

  Each has its own `data/delta/index.txt`. Sources: https://world.openfoodfacts.org/data, https://world.openbeautyfacts.org/data, https://world.openpetfoodfacts.org/data, https://world.openproductsfacts.org/data
- **Delta files.**
  - The four `index.txt` files were read on 2026-12-05. Each listed 13 files, newest first, named `openfoodfacts_products_<from>_<to>.json.gz` (prefixes `openbeautyfacts_`, `openpetfoodfacts_` and `openproductsfacts_` for the others).
  - The OFF data page says: "Daily delta exports are provided for the previous 14 days". The file name holds "UNIX timestamp of the first and the last change". The files are imported with `mongoimport`, and "due to the nature of `mongoexport`, the delta files cannot tell you about deleted products". Removing deleted products needs the full dump.
- **Image URLs** (https://openfoodfacts.github.io/openfoodfacts-server/api/how-to-download-images/):
  - Pad the barcode to 13 digits and split it into the folders `/(...)(...)(...)(.*)/`.
  - A selected image is `<type>_<lc>.<rev>.<100|200|400|full>.jpg`. `rev` comes from the image entry.
- **Product schema changes** (https://openfoodfacts.github.io/documentation/docs/Product-Opener/api/ref-api-and-product-schema-change-log/):
  - 1002: images split into `uploaded` and `selected`.
  - 1003: nutrition becomes `nutrition.aggregated_set` ("still under active development").
  - 1004: `tags_sources`.

  The conversion rules follow Product Opener's own `ProductSchemaChanges.pm` (`convert_schema_1003_to_1002`, `convert_schema_1001_to_1002`).
- **GitHub limits** (https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases):
  - Each release asset must be "under 2 GiB".
  - "Up to 1000 release assets" per release.
  - "no limit on the total size of a release, nor bandwidth usage".
  - `/releases/latest/download/<asset>` links to the latest release's asset (https://docs.github.com/en/repositories/releasing-projects-on-github/linking-to-releases).
- **`workflow_dispatch` from the workflow itself.** Events triggered by `GITHUB_TOKEN` do not start new runs, except that "`workflow_dispatch` and `repository_dispatch` events always create workflow runs" (https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow). The delta job uses this to start a full build after a gap.
- **Truncated exports.** Truncated exports happened in 2025–2026 (for example, about 0.7M products instead of about 4M). A maintainer said on 2026-05-07 that this was fixed (https://forum.openfoodfacts.org/t/jsonl-file-massive-file-size-reduction/2071). Both the build and the importer refuse a drop of more than 5%.

## Not verified (check on the first real run)

1. **Which product schema version the JSONL and delta exports actually contain.** The code handles the classic layout and the 1002, 1003 and 1004 layouts, but no real export line could be read from this environment (network blocked).
2. **Whether the JSONL carries `product_type`.** If it does not, the type is taken from the source database.
3. **Image hosts for OPFF and OPF** (`images.openpetfoodfacts.org`, `images.openproductsfacts.org`). They are assumed to follow the OFF pattern.
4. **Whether 1003 `aggregated_set` values are already in standard units** (grams, kcal). They are copied as Product Opener's own downgrade copies them.
5. **Real sizes and run times.**
   - Estimates come from `tests/bench_scale.py`: about 0.8 KB per row in SQLite and about 0.6 KB per row compressed.
   - The absolute floors in the workflow are `off>=2.5M`, `obf>=40k`, `opf>=20k` and `opff>=8k` rows *after* empty records are dropped. Tune them after the first build.
6. **Daily delta file sizes**, and whether mongoexport wraps numbers (the code unwraps `$numberLong`, `$date`, `$oid` and the other extended-JSON wrappers).
7. **Hostinger:** the PHP CLI path in cron and the real per-process time limit (see `server/README.md`).

## USDA FoodData Central rows (source `usda`, added 2026-12-06)

Verified on 2026-12-06:
- **File.** https://fdc.nal.usda.gov/download-datasets links the Branded Foods CSV as `https://fdc.nal.usda.gov/fdc-datasets/FoodData_Central_branded_food_csv_<YYYY-MM-DD>.zip` (latest: 2026-10-29, "432M zipped / 3G unzipped"; earlier: 2026-04-30, 2025-12-18, 2025-04-24). `build/usda.py resolve` reads that page and takes the newest date; if the page cannot be read it reuses the previous build's URL.
- **Per 100 g/ml.** Data dictionary (https://fdc.nal.usda.gov/portal-data/external/dataDictionary): `food_nutrient.amount` is the "Amount of the nutrient per 100g of food. Specified in unit defined in the nutrient". Branded Foods documentation (https://fdc.nal.usda.gov/GBFPD_Documentation): "USDA standardizes the reported values by calculating nutrient values per 100 grams from those values provided per serving"; "Data are converted to a 100-unit basis, either gram (g) or milliliter (ml)". So no basis conversion is done here; only sodium mg → g (salt = sodium × 2.5) and carbohydrate minus dietary fibre, because the US "Total Carbohydrate" includes fibre (https://www.accessdata.fda.gov/scripts/InteractiveNutritionFactsLabel/total-carbohydrate.cfm) while the app follows the EU/OFF convention (fibre separate; otherwise its macro-sum and energy checks count fibre twice).
- **Versions.** Data dictionary: in `branded_food.gtin_upc`, "Duplicate codes signify an update to the GTIN/UPC product"; "use the publication_date found in the food table to distinguish when each update was published". The build keeps the latest `publication_date` per normalised GTIN.
- **Licence.** CC0 1.0, citation requested (https://fdc.nal.usda.gov/api-guide). See `ATTRIBUTION.md`.
- **Size.** USDA says "About 450,000 food and beverage products" (https://fdc.nal.usda.gov/docs/USDA_GBFPD_1-Pager_v6_August2026.pdf). How many of them OFF lacks is **not verified**: `docs/COVERAGE_RESEARCH.md` estimates 100k–160k. At about 0.8 KB per row that is roughly 80–130 MB more in the SQLite file (about 60–100 MB in the gzipped parts). The manifest's `sources.usda` reports the real counts (`gtins`, `in_off_family`, `kept`, `bad_gtin`, `nutrient_conflicts`, ...).

How it fits:
- Weekly full build: the OFF family is loaded first, then `--usda <zip>` adds only barcodes (and UPC-A/EAN-13 twins) that are not there yet, then the FTS index is built over everything.
- Refresh: the workflow caches the zip by file name, so it is downloaded only when USDA publishes a new one (about every six months); each weekly build re-reads it.
- Daily deltas carry only OFF family rows. USDA rows have `off_last_modified = NULL`, so a delta row for the same barcode replaces them (same upsert rule in `delta.py` and `server/import.php`).
- Guards: `--min-rows usda=20000` and a 30 % drop limit for `usda` (USDA rows shrink as OFF grows); the importer uses the same 30 % for `usda`.
- Memory stays flat: the CSVs are streamed from the zip (`unzip -p` is used if the zip uses Deflate64); version choice and the nutrient join go through a temporary SQLite file.

Not verified (check on the first real run): the exact column set of the current CSV (the code reads columns by name and tolerates missing ones), whether the zip uses Deflate64, real run time (expected a few minutes), and the real row count.

## Running the tests

```
python3 tests/test_mirror.py          # 14 end-to-end tests, about 3 s, needs python3 + php
python3 tests/test_ocr.py             # 16 auto-OCR tests (extraction, gates, runner, importer), about 5 s; node optional
python3 tests/test_usda.py            # 12 USDA source tests on tests/usda_samples/ (CSV fixture), about 1 s
python3 tests/bench_scale.py 200000   # optional scale benchmark
```
