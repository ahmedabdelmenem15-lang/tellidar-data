<?php
/**
 * Settings for import.php. Copy to import-config.php (same folder, outside public_html) and
 * replace USER and OWNER. Every path is absolute.
 */
return [
    // The workflow publishes index.json on the newest (latest) release of the public data repo.
    'index_url' => 'https://github.com/OWNER/tellidar-data/releases/latest/download/index.json',

    // The mirror file, next to the app's own database (separate file; the app opens it read-only).
    'db_path' => '/home/USER/domains/tellidar.com/tellidar-app/storage/off_mirror.sqlite',

    // Downloads, the half-built next database and state.json. Must be on the same disk as db_path.
    'work_dir' => '/home/USER/domains/tellidar.com/tellidar-app/storage/mirror-work',

    'log_file' => '/home/USER/domains/tellidar.com/tellidar-app/storage/logs/mirror-import.log',

    // Seconds of work per cron run. Hostinger stops a script at 300 s: keep a margin.
    'time_budget' => 240,

    // Rows per transaction when applying a daily patch (each transaction takes about a second).
    'batch_rows' => 2000,

    // Refuse a new full build with fewer than 95 % of the installed rows (truncated upstream export).
    'min_ratio' => 0.95,

    // true = also run PRAGMA quick_check before going live (slow on a 5 GB file; checksums already
    // prove the file is byte-identical to what the build verified).
    'quick_check' => false,

    // true = keep off_mirror.sqlite.previous after a swap (needs one more database's worth of disk).
    'keep_previous' => false,

    // ---- import-ocr.php (auto-OCR data, docs/AUTO_OCR.md) ----
    // Fixed release tag "auto-ocr" of the same public repo (a pre-release, never "latest").
    'ocr_index_url' => 'https://github.com/OWNER/tellidar-data/releases/download/auto-ocr/auto-ocr-index.json',
    // Where the app's AutoOcrSource reads it (config 'auto_ocr.path' => 'auto' = storage/auto_ocr.sqlite).
    'ocr_db_path' => '/home/USER/domains/tellidar.com/tellidar-app/storage/auto_ocr.sqlite',
    // Refuse a new auto-OCR build with fewer than 50 % of the installed rows (truncated or broken run).
    'ocr_min_ratio' => 0.5,

    // ---- import-webfound.php (products found on the open web, cron every 30 min) ----
    // records.jsonl written by the scheduled web-search task (fetched with If-None-Match, so unchanged = no download).
    'webfound_url' => 'https://raw.githubusercontent.com/OWNER/tellidar-data/main/webfound/records.jsonl',
    // Where the app's WebFoundSource reads it (config 'webfound.path' => 'auto' = storage/webfound.sqlite).
    'webfound_db_path' => '/home/USER/domains/tellidar.com/tellidar-app/storage/webfound.sqlite',
    'webfound_work_dir' => '/home/USER/domains/tellidar.com/tellidar-app/storage/webfound-work',
    // The installed app: its validators (ingredient gates, additive detector, nutrition checks) are used as-is.
    'app_root' => '/home/USER/domains/tellidar.com/tellidar-app',
    'kb_dir' => '/home/USER/domains/tellidar.com/tellidar-app/data',
    // Refuse a file that gives fewer than 50 % of the installed products (broken or truncated file).
    'webfound_min_ratio' => 0.5,
];
