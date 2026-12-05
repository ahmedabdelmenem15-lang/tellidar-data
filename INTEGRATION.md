# Integrating the mirror into the app (for the app engineer)

**Scope.** 1 new file and 4 small edits. The patch is opt-in: with no mirror file present, the app behaves exactly as it does today. No schema change, no new dependency, **no CSP change** (the mirror is read on the server; the images it points to are on `images.openfoodfacts.org` and `images.openbeautyfacts.org`, which `img-src` already allows).

**Ready-made patch:** `mirror/integration/app-integration.patch`.
- It was made against a snapshot of `app/` taken on 2026-12-05 03:25 (Cairo time).
- From the project root, check it with `patch -p1 --dry-run < mirror/integration/app-integration.patch`, then run it without `--dry-run`. `git apply` also works.
- The app is changing, so if a hunk fails, apply the edits below by hand. Each one is anchored on existing code, not on line numbers.
- **Tested** on that snapshot: `php tests/run.php` gives the new `MirrorTest` 3/3 passed, and no new failures. The snapshot already had 16 failing tests from work in progress (UX, V12 and other text changes). Exactly the same 16 fail with and without the patch.

## 1. New file `src/Data/MirrorSource.php`

Copy `mirror/integration/MirrorSource.php` unchanged (namespace `Tellidar\Data`, no other app dependency).

| Method | What it does |
|---|---|
| `MirrorSource::open(?string $path, array $sources = ['off','obf']): ?self` | Returns `null` if the file is not there |
| `fetch(string $barcode)` | Same return shape as `ProductSource::fetch()`, plus `barcode` and `last_modified`. Tries the 12/13-digit UPC/EAN variants like `ProductRepository::lookup()`. Returns `['status' => 'unavailable']` if the file is locked or broken, so the caller falls back to the API. |
| `search(string $q, int $limit = 24)` | FTS5 name/brand search, Arabic-normalised (alef forms, ya/alef maksura, ta marbuta/heh, hamza carriers, harakat, tatweel, Arabic-Indic digits, Latin accents; `حليب` also matches `الحليب`) |
| `info()` | `build_id`, `built_at`, `applied_seq`, `total_rows`, … |
| `decodePayload()` | The stored payload is zlib-compressed JSON with the API v2 field names. This returns the array `new Product($barcode, $source, $raw, $now)` expects, rebuilding `image_front_small_url`. |

It opens the file **read-only** (`PDO::SQLITE_OPEN_READONLY`, busy_timeout 2 s). **Do not** switch it to WAL or write to it.

## 2. `src/Support/Config.php`: defaults (after the `'off' => [...]` block)

```php
'mirror' => [
    'path' => $root . '/storage/off_mirror.sqlite',   // installed by mirror/server/import.php; no file = off
    'sources' => ['off', 'obf'],                       // add 'opff','opf' only after step 6
    'search' => true,                                  // local FTS search instead of OFF's search API
],
```

Optionally document `'mirror' => ['path' => null]` in `config.sample.php` (this disables the mirror). Nothing is needed in `config.php`.

## 3. `src/App.php`

- Add `use Tellidar\Data\MirrorSource;`, plus the properties `private ?MirrorSource $mirror = null; private bool $mirrorChecked = false;`.
- Add `public function mirror(): ?MirrorSource`. It opens lazily from `mirror.path` and `mirror.sources`, and returns `null` in fixtures mode (`off.fixtures_dir`), so the existing tests never touch a mirror.
- Add `setMirror(?MirrorSource)` for tests.
- In `products()`, pass `$this->mirror()` as the new **last** argument of `new ProductRepository(...)`.

## 4. `src/Data/ProductRepository.php`

- **Constructor:** add the last parameter `private ?MirrorSource $mirror = null`. The default is `null`, so every existing caller and test is unchanged.
- **New private helper `fromMirror(string $barcode, int $now): ?Product`.** On a hit it builds the `Product`, calls `$this->store($product)` (so `off_products` and `tl_scores` fill exactly as after an API answer: alternatives, sitemaps and local search keep working), and returns it.
- **`lookup()`:** right **before** `$stale = …; if (!$mayFetch())`, add:
  ```php
  if (($fromMirror = $this->fromMirror($barcode, $now)) !== null) {
      return ['status' => self::LOOKUP_FOUND, 'product' => $fromMirror];
  }
  ```
  A mirror hit therefore needs **no upstream call and no rate-limit budget**, like a cache hit today. A miss (products newer than the last daily patch, or empty records the build drops) goes to the API exactly as now. When a cached row is older than `off.cache_ttl_days`, the mirror refreshes it for free. With the mirror on, you may lower `cache_ttl_days` (for example to 7).
- **`drainRefreshQueue()`:** before `if (!$mayFetch())`, if `fromMirror($code, time())` hits, delete the queue row and `continue`.
- **`searchLocal()`:** after the existing cache query, if the result list is shorter than `$limit`, append `$this->mirror->search($q, $limit)` hits that were not already shown. Each one becomes `['product' => new Product(...), 'score' => (score from tl_scores or null)]`. The search template already shows `?` when there is no score.

## 5. `src/Controllers/SearchController.php`

Skip the OFF search API when the mirror answers searches:

```php
$mirrorSearch = $this->app->mirror() !== null && $this->app->config->get('mirror.search', true);
if ($q !== '' && mb_strlen($q) >= 3 && $this->app->config->get('off.search_enabled') && !$mirrorSearch) {
```

## 6. Later, only if pet food (OPFF) and other products (OPF) should be shown

The mirror already contains them. `MirrorSource` hides them by default (`mirror.sources = ['off','obf']`), because the app is not ready for them:

- **`Product::kind()`** returns `food` for any source except `obf`. OPFF rows (`product_type` `petfood`) would get human Nutri-Score and NOVA analysis, and OPF rows (`product`) would get food analysis. Add the kinds `pet` and `product`, with no score, or a suitable one.
- **CSP:** add `https://images.openpetfoodfacts.org https://images.openproductsfacts.org` to `img-src` in `App::harden()`. `Product::safeImage()` already accepts those domains.
- **`off_products.source`** is `VARCHAR(4)`. `opff` fits.
- **Attribution:** add "Open Pet Food Facts" and "Open Products Facts" to the footer and About text.

## 7. Attribution (needed when the mirror goes live)

The ODbL derivative is published by the data repository's releases (see `mirror/README.md`). The site must:

- Keep the existing footer and About notice, and add one sentence to About with a link to the data. For example: "Our copy of the database is published under the ODbL: github.com/OWNER/tellidar-data/releases".
- Keep the existing link from each product page to the OFF/OBF product page.

## 8. Not needed

- **No migration.** The mirror is a separate SQLite file. It works the same when the app's main database is MySQL, because `pdo_sqlite` is still required, and it is present on Hostinger.
- **No cron in the app.** `mirror/server/import.php` runs on its own (see `mirror/server/README.md`).
- **No change to `OffApiSource`.**

## Storage on the 20 GB Hostinger plan

| Item | Size | Notes |
|---|---|---|
| `storage/off_mirror.sqlite` | **about 4 GB** (plan 3–5 GB) **[ESTIMATE]** | 5.1M products × about 0.8 KB/row, measured on 200k synthetic products with fairly complete records (`tests/bench_scale.py`: 796 B/row with zlib payloads). Empty records are dropped, so the real count is lower. |
| Weekly swap peak | **about 9–10 GB** for an hour or two | Old file + new file + one part, about 1 GiB. Parts are deleted as soon as they are inflated. |
| Weekly download | about 3 GB | Free, from GitHub releases |
| Daily patch | tens of MB **[UNVERIFIED]** | |
| `keep_previous` | +4 GB permanently | Off by default |
| App's own DB (`tellidar.sqlite`), logs | unchanged | `off_products` keeps caching only products people actually open |

So reserve about 10 GB of the 20 GB for the mirror. That leaves room for the two other sites. If disk gets tight:

- Keep the default `--payload zlib` (plain JSON would be about 2× larger).
- Drop OPF and OPFF from the build: `--source` only `off` and `obf` (saves about 2–3%).
- Narrow `NUTRIENTS` / `TAG_FIELDS` in `build/mirror_common.py`.

Before the first install, `import.php` checks free space and refuses to start if it is short.
