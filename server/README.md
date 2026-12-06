# Hostinger side: `import.php`

`import.php` is one standalone PHP 8.3 file. It needs no Composer, only extensions every Hostinger PHP has: curl, zlib, pdo_sqlite and json. It installs the weekly mirror build and applies the daily patches into `tellidar-app/storage/off_mirror.sqlite`, a separate file next to the app's own database.

## One-time setup (about 5 minutes)

Replace `USER` with your hPanel username (the `u123456789` part of your home path, shown in **File Manager**). Replace `OWNER` with the GitHub account that holds the public `tellidar-data` repository.

1. **Upload the files.** In hPanel → **Files → File Manager**, create the folder `domains/tellidar.com/tellidar-mirror/`. It must sit **next to** `public_html` and `tellidar-app`, never inside `public_html`. Upload `import.php` into it.
2. **Create the config.** Upload `import-config.sample.php` as `import-config.php` in the same folder. Edit it:
   - `index_url` → `https://github.com/OWNER/tellidar-data/releases/latest/download/index.json`
   - the three paths: replace `USER`. The defaults put the mirror in `tellidar-app/storage/`, which the app's update instructions already say to keep.
3. **Add the cron job.** In hPanel → **Websites → Manage → Cron Jobs** (Hostinger runs cron on UTC):
   - Type: **PHP**
   - Command (the path to the .php file): `/home/USER/domains/tellidar.com/tellidar-mirror/import.php`
   - Schedule: **every 15 minutes**, i.e. cron expression `*/15 * * * *`. In the manual fields, set minute `*/15` and every other field `*`.

   If you prefer the **Custom** type, the equivalent command is:

   ```
   php /home/USER/domains/tellidar.com/tellidar-mirror/import.php --config=/home/USER/domains/tellidar.com/tellidar-mirror/import-config.php
   ```

   If `php` is not found or is not 8.x, replace it with the full PHP 8.3 binary path from hPanel (often `/usr/bin/php` or `/opt/alt/php83/usr/bin/php`) **[UNVERIFIED]**.
4. **Wait for the first full install.** It takes several cron runs, each doing at most 240 s of work: about 3 GB to download and about 4 GB to write **[ESTIMATE]**. Check progress with **View output** in the cron list, or in `tellidar-app/storage/logs/mirror-import.log`. The line `build … is live` means the app can use it.

Nothing else is needed. Every later run is a single small HTTPS request when nothing changed.

5. **Auto-OCR data (optional, docs/AUTO_OCR.md).** Upload `import-ocr.php` next to `import.php`, add the three `ocr_*` lines of `import-config.sample.php` to `import-config.php`, and add a second cron job: type **PHP**, command `/home/USER/domains/tellidar.com/tellidar-mirror/import-ocr.php`, every 30 minutes (`7,37 * * * *`). It installs `tellidar-app/storage/auto_ocr.sqlite` (resumable download, sha256-checked, atomic rename); log: `storage/logs/auto-ocr-import.log`; `php import-ocr.php --status` shows what is installed.
6. **Products found on the web (optional).** Upload `import-webfound.php` next to `import.php`, add the `webfound_*`, `app_root` and `kb_dir` lines of `import-config.sample.php` to `import-config.php` (replace OWNER/USER), and add a cron job: type **PHP**, command `/home/USER/domains/tellidar.com/tellidar-mirror/import-webfound.php`, every 30 minutes (`19,49 * * * *`). It fetches `webfound/records.jsonl` from the public data repository only when it changed (ETag), checks every line with the installed app's own rules (ingredient gates, additive detector, nutrition checks), keeps the newest record per barcode and installs `tellidar-app/storage/webfound.sqlite` atomically. `php import-webfound.php --status` shows what is installed and how many lines were rejected, and why. The app must be updated first (it provides `src/Data/WebFound.php`).

## What each run does

1. Takes a lock, so overlapping runs exit at once, and reads `index.json` from the latest GitHub release.
2. **If a new weekly build is out:**
   - Refuses it if it has fewer than 95% of the installed rows (`min_ratio`), which protects against truncated upstream exports.
   - Checks disk space: the new database plus the largest part plus 256 MB.
   - Then, part by part: a resumable HTTPS download (Range requests, so a run cut off at the time limit continues next run), a sha256 check, then the part is inflated at its offset into `mirror-work/full/next.sqlite` with a second sha256 check. The `.gz` is deleted.
   - When all parts are in: checks the file size, the build id and the row counts (total and per source).
   - Then `rename()`s `next.sqlite` over `off_mirror.sqlite`. This is atomic. Pages already reading the old file finish on it.
3. **If daily patches are out for the installed build:** downloads each one, checks its sha256, and upserts its rows in transactions of 2,000. The byte offset is saved after every commit, so a stopped run resumes exactly there. A row only replaces a newer one if its `last_modified_t` is the same or later.
4. Writes `mirror-work/state.json` and the log. The log is rotated at 5 MB.

## Commands

```
php import.php --status        # what is installed, pending, free disk
php import.php --force-full    # reinstall the latest build
php import.php --allow-drop    # accept a build that is >5% smaller (only after checking why)
```

Exit codes:

| Code | Meaning |
|---|---|
| 0 | OK or progressed |
| 1 | Error (network, bad index) |
| 3 | Refused by the row-count guard |
| 4 | Checksums or counts still wrong after 3 attempts |

## Disk use (20 GB plan) [ESTIMATE, from tests/bench_scale.py]

| | Size |
|---|---|
| `off_mirror.sqlite` (about 5M products) | about 4 GB (plan for 3–5 GB) |
| During a weekly swap (old file + new file + one part) | about 9–10 GB peak, for an hour or two once a week |
| `mirror-work/` between swaps | a few MB |
| `keep_previous => true` | +4 GB, permanently |

Files: about 10, so inodes are not a concern.

## Notes

- **The mirror is read-only for the app.** Only `import.php` writes it, and always with a rollback journal (never WAL), because the file is replaced with `rename()`.
- **If a patch run crashes mid-transaction,** SQLite leaves `off_mirror.sqlite-journal`. The next importer run rolls it back automatically. Until then the app's MirrorSource may fail to open the file. It then falls back to the live OFF API, so nothing breaks.
- **Deleted products:** daily patches cannot remove products deleted upstream (OFF's delta files do not list deletions). They disappear at the next weekly build.
- **Time budget:** `time_budget` defaults to 240 s. Hostinger stops scripts at 300 s per the brief. Their published plan limits mention `max_execution_time` 360 s. The real limit for cron processes is **[UNVERIFIED]**: keep 240.
