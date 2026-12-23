<?php
declare(strict_types=1);

/**
 * Tellidar mirror importer for Hostinger cron (standalone PHP 8.3, no Composer).
 *
 *   php import.php        (reads import-config.php next to this file)
 *   php import.php --config=/home/USER/domains/tellidar.com/tellidar-mirror/import-config.php
 *   php import.php --config=... --status        show what is installed / pending
 *   php import.php --config=... --force-full    re-install the latest full build
 *   php import.php --config=... --allow-drop    accept a build whose row count dropped > 5 %
 *
 * Every run does as much as fits in `time_budget` seconds (default 240, Hostinger stops
 * scripts at 300 s) and stores its progress in <work_dir>/state.json, so the next cron run
 * continues where this one stopped:
 *
 *   1. GET index.json (latest GitHub release): the full build's manifest + the daily patches.
 *   2. New full build?  For each part: resumable HTTPS download (Range) -> sha256 check ->
 *      inflate into <work_dir>/full/next.sqlite at the part's offset -> sha256 check of the
 *      inflated bytes. When every part is in: size + build id + row counts are verified,
 *      then next.sqlite is renamed over the live file (atomic on one filesystem).
 *   3. Daily patches (newest build only, in order): download -> sha256 -> upsert in
 *      transactions of `batch_rows` rows, saving the byte offset after every commit.
 *
 * Exit codes: 0 ok (finished or progressed), 1 error (network, bad index), 3 refused by the
 * row-count guard, 4 integrity failure (checksums or counts do not match after 3 attempts).
 */

const IMPORTER_VERSION = '1.0';
const SUPPORTED_SCHEMA = 1;
const ROW_COLUMNS = [
    'barcode', 'source', 'status', 'product_name', 'product_name_ar', 'product_name_en', 'brands',
    'main_category', 'image_url', 'has_ingredients', 'has_nutrition', 'has_image', 'off_last_modified',
    'payload', 'fetched_at', 'fts_names', 'fts_brands',
];
const INT_COLUMNS = ['has_ingredients', 'has_nutrition', 'has_image', 'off_last_modified', 'fetched_at'];
const KNOWN_SOURCES = ['off', 'obf', 'opff', 'opf'];

final class ImportError extends RuntimeException
{
}

final class MirrorImporter
{
    private array $state = [];
    private float $deadline;
    private string $stateFile;
    /** @var resource|null */
    private $lock = null;

    public function __construct(private array $cfg, private array $opts = [])
    {
        $this->deadline = microtime(true) + (float) $cfg['time_budget'];
        $this->stateFile = $cfg['work_dir'] . '/state.json';
    }

    // ------------------------------------------------------------------ entry points

    public function run(): int
    {
        if (!is_dir($this->cfg['work_dir']) && !mkdir($this->cfg['work_dir'], 0775, true) && !is_dir($this->cfg['work_dir'])) {
            $this->log('ERROR cannot create work_dir ' . $this->cfg['work_dir']);
            return 1;
        }
        $this->lock = fopen($this->cfg['work_dir'] . '/import.lock', 'c');
        if ($this->lock === false || !flock($this->lock, LOCK_EX | LOCK_NB)) {
            $this->log('another import is still running; nothing to do');
            return 0;
        }
        try {
            $this->state = $this->loadState();
            if (isset($this->opts['status'])) {
                echo json_encode($this->status(), JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE), PHP_EOL;
                return 0;
            }
            $index = $this->fetchIndex();
            $installed = $this->state['installed'] ?? null;
            if ($installed !== null && !is_file($this->cfg['db_path'])) {
                $this->log('state says a build is installed but ' . $this->cfg['db_path'] . ' is missing: reinstalling');
                $installed = null;
                unset($this->state['installed']);
            }
            if ($installed === null || $installed['build_id'] !== $index['build_id'] || isset($this->opts['force-full'])) {
                if (!$this->fullImport($index)) {
                    $this->saveState();
                    return 0; // progressed; the next cron run continues
                }
                unset($this->opts['force-full']);
            }
            $this->applyPatches($index);
            $this->saveState();
            return 0;
        } catch (ImportError $e) {
            $this->log('ERROR ' . $e->getMessage());
            $this->saveState();
            return $e->getCode() ?: 1;
        } catch (Throwable $e) {
            $this->log('ERROR ' . get_class($e) . ': ' . $e->getMessage());
            $this->saveState();
            return 1;
        } finally {
            flock($this->lock, LOCK_UN);
            fclose($this->lock);
        }
    }

    private function status(): array
    {
        $db = $this->cfg['db_path'];
        return [
            'db_path' => $db,
            'db_exists' => is_file($db),
            'db_size' => is_file($db) ? filesize($db) : null,
            'installed' => $this->state['installed'] ?? null,
            'pending_full' => isset($this->state['pending']) ? array_diff_key($this->state['pending'], ['manifest' => 1]) : null,
            'patch_progress' => $this->state['patch_progress'] ?? null,
            'free_disk' => @disk_free_space($this->cfg['work_dir']) ?: null,
        ];
    }

    // ------------------------------------------------------------------ index

    private function fetchIndex(): array
    {
        $body = $this->httpGet($this->cfg['index_url']);
        $index = json_decode($body, true);
        if (!is_array($index) || (int) ($index['format'] ?? 0) !== 1 || !is_array($index['manifest'] ?? null)) {
            throw new ImportError('index.json is not a Tellidar mirror index');
        }
        $m = $index['manifest'];
        if (!preg_match('/^[0-9A-Za-z._-]{1,64}$/', (string) ($index['build_id'] ?? '')) || $m['build_id'] !== $index['build_id']) {
            throw new ImportError('index.json has an invalid build id');
        }
        if ((int) ($m['schema_version'] ?? 0) !== SUPPORTED_SCHEMA) {
            throw new ImportError('mirror schema ' . ($m['schema_version'] ?? '?') . ' is not supported by this importer (' . SUPPORTED_SCHEMA . '): update import.php');
        }
        if (!is_int($m['db']['size'] ?? null) || !is_int($m['total_rows'] ?? null) || !is_array($m['sources'] ?? null)) {
            throw new ImportError('manifest is missing db size, row counts or sources');
        }
        if (!is_array($m['parts'] ?? null) || !$m['parts']) {
            throw new ImportError('manifest lists no parts');
        }
        foreach ($m['parts'] as $p) {
            if (!preg_match('/^[A-Za-z0-9._-]+$/', (string) ($p['name'] ?? '')) || !preg_match('/^[0-9a-f]{64}$/', (string) ($p['gz_sha256'] ?? ''))) {
                throw new ImportError('manifest has an invalid part entry');
            }
        }
        $index['asset_base_url'] = (string) (($index['asset_base_url'] ?? '') ?: ($m['asset_base_url'] ?? ''));
        if ($index['asset_base_url'] === '') {
            // Default: assets sit next to index.json (…/releases/download/<tag>/ or …/latest/download/).
            $index['asset_base_url'] = preg_replace('#[^/]+$#', '', $this->cfg['index_url']);
        }
        $index['asset_base_url'] = rtrim($index['asset_base_url'], '/') . '/';
        $this->checkUrl($index['asset_base_url']);
        return $index;
    }

    // ------------------------------------------------------------------ full import

    /** @return bool true when the build is installed, false when more cron runs are needed */
    private function fullImport(array $index): bool
    {
        $m = $index['manifest'];
        $fullDir = $this->cfg['work_dir'] . '/full';
        $pending = $this->state['pending'] ?? null;
        if ($pending === null || $pending['build_id'] !== $m['build_id']) {
            $this->cleanDir($fullDir);
            @mkdir($fullDir, 0775, true);
            $this->guardCounts($m);
            $this->checkDisk($m);
            $pending = ['build_id' => $m['build_id'], 'started_at' => time(), 'parts' => [], 'attempts' => 0];
            $this->log(sprintf('new full build %s: %d rows, %d parts, %.2f GB download, %.2f GB on disk',
                $m['build_id'], $m['total_rows'], count($m['parts']),
                array_sum(array_column($m['parts'], 'gz_size')) / 1e9, $m['db']['size'] / 1e9));
        }
        $this->state['pending'] = &$pending;
        $next = $fullDir . '/next.sqlite';
        if (!is_file($next)) {
            $fh = fopen($next, 'c+b');
            ftruncate($fh, (int) $m['db']['size']); // sparse; parts are written at their offsets
            fclose($fh);
        }
        $parts = $m['parts'];
        usort($parts, static fn($a, $b) => $a['index'] <=> $b['index']);
        foreach ($parts as $part) {
            $name = $part['name'];
            $ps = $pending['parts'][$name] ?? ['gz_ok' => false, 'inflated' => false, 'attempts' => 0];
            if ($ps['inflated']) {
                continue;
            }
            $gz = $fullDir . '/' . $name;
            if (!$ps['gz_ok']) {
                if (!$this->download($index['asset_base_url'] . rawurlencode($name), $gz, (int) $part['gz_size'])) {
                    $pending['parts'][$name] = $ps;
                    $this->log(sprintf('part %s: %.1f/%.1f MB downloaded, continuing next run', $name, (@filesize($gz) ?: 0) / 1e6, $part['gz_size'] / 1e6));
                    return false;
                }
                if (hash_file('sha256', $gz) !== $part['gz_sha256']) {
                    @unlink($gz);
                    $ps['attempts']++;
                    $pending['parts'][$name] = $ps;
                    $this->log("part $name: sha256 mismatch, discarded (attempt {$ps['attempts']})");
                    if ($ps['attempts'] >= 3) {
                        throw new ImportError("part $name failed verification 3 times", 4);
                    }
                    return false;
                }
                $ps['gz_ok'] = true;
                $pending['parts'][$name] = $ps;
                $this->saveState();
            }
            // Inflating 1 GiB takes ~10-40 s on shared hosting; keep a safety margin.
            $need = 15 + (int) ceil($part['raw_size'] / (25 * 1024 * 1024));
            if ($this->timeLeft() < $need) {
                $this->log("part $name downloaded; inflating next run (needs ~{$need}s)");
                return false;
            }
            $sha = $this->inflateInto($gz, $next, (int) $part['raw_offset'], (int) $part['raw_size']);
            if ($sha !== $part['raw_sha256']) {
                @unlink($gz);
                $ps = ['gz_ok' => false, 'inflated' => false, 'attempts' => $ps['attempts'] + 1];
                $pending['parts'][$name] = $ps;
                $this->log("part $name: inflated data does not match its sha256, discarded");
                if ($ps['attempts'] >= 3) {
                    throw new ImportError("part $name failed verification 3 times", 4);
                }
                return false;
            }
            $ps['inflated'] = true;
            $pending['parts'][$name] = $ps;
            if (empty($this->cfg['keep_parts'])) {
                @unlink($gz);
            }
            $this->log("part $name installed");
            $this->saveState();
            if ($this->stopForTests()) {
                return false;
            }
        }

        // All parts are in place: verify the reassembled database before it goes live.
        clearstatcache();
        if (filesize($next) !== (int) $m['db']['size']) {
            throw new ImportError('reassembled database has the wrong size', 4);
        }
        $this->verifyDatabase($next, $m);
        $this->swap($next);
        $this->state['installed'] = [
            'build_id' => $m['build_id'],
            'built_at' => $m['built_at'] ?? null,
            'total_rows' => (int) $m['total_rows'],
            'sources' => array_map(static fn($s) => ['rows' => (int) ($s['rows'] ?? 0)], $m['sources']),
            'applied_seq' => 0,
            'installed_at' => time(),
        ];
        unset($this->state['pending'], $this->state['patch_progress']);
        $this->cleanDir($fullDir);
        $this->cleanDir($this->cfg['work_dir'] . '/patches');
        $this->log(sprintf('build %s is live (%d rows)', $m['build_id'], $m['total_rows']));
        $this->saveState();
        return true;
    }

    /** Refuse a build that is much smaller than the installed one (truncated upstream export). */
    private function guardCounts(array $m): void
    {
        $inst = $this->state['installed'] ?? null;
        if ($inst === null || isset($this->opts['allow-drop'])) {
            return;
        }
        $ratio = (float) $this->cfg['min_ratio'];
        $problems = [];
        if ((int) $m['total_rows'] < $ratio * (int) $inst['total_rows']) {
            $problems[] = "total {$m['total_rows']} < {$ratio} x {$inst['total_rows']}";
        }
        foreach ($inst['sources'] ?? [] as $s => $v) {
            $now = (int) ($m['sources'][$s]['rows'] ?? 0);
            // USDA rows (barcodes no OFF database has) shrink as OFF grows and change with each
            // twice-yearly USDA release: same 30 % limit as the build's guard for that source.
            $r = $s === 'usda' ? min($ratio, 0.70) : $ratio;
            if ((int) $v['rows'] > 0 && $now < $r * (int) $v['rows']) {
                $problems[] = "$s $now < {$r} x {$v['rows']}";
            }
        }
        if ($problems) {
            throw new ImportError('build ' . $m['build_id'] . ' refused, row counts dropped: ' . implode('; ', $problems) . ' (run with --allow-drop to accept)', 3);
        }
    }

    private function checkDisk(array $m): void
    {
        // The new file is written next to the live one, part by part; each downloaded part is
        // deleted once inflated, so the peak is: new database + the largest part (+ margin).
        $gz = array_column($m['parts'], 'gz_size');
        $need = (int) $m['db']['size'] + (empty($this->cfg['keep_parts']) ? max($gz) : array_sum($gz)) + 256 * 1024 * 1024;
        $free = @disk_free_space($this->cfg['work_dir']);
        if ($free !== false && $free < $need) {
            throw new ImportError(sprintf('not enough disk space: %.2f GB free, %.2f GB needed', $free / 1e9, $need / 1e9));
        }
        $dbDir = dirname($this->cfg['db_path']);
        if (!is_dir($dbDir)) {
            throw new ImportError("db_path folder $dbDir does not exist");
        }
        $a = @stat($dbDir);
        $b = @stat($this->cfg['work_dir']);
        if ($a && $b && $a['dev'] !== $b['dev']) {
            throw new ImportError('work_dir and db_path must be on the same filesystem (atomic rename)');
        }
    }

    /** Inflate one gzip part and write it at $offset; returns the sha256 of the inflated bytes. */
    private function inflateInto(string $gz, string $target, int $offset, int $size): string
    {
        $in = gzopen($gz, 'rb');
        $out = fopen($target, 'c+b');
        if ($in === false || $out === false) {
            throw new ImportError("cannot open $gz or $target");
        }
        fseek($out, $offset);
        $h = hash_init('sha256');
        $written = 0;
        while (!gzeof($in)) {
            $chunk = gzread($in, 4 * 1024 * 1024);
            if ($chunk === false) {
                break;
            }
            if ($chunk === '') {
                continue;
            }
            if ($written + strlen($chunk) > $size) {
                $written = -1; // longer than announced
                break;
            }
            hash_update($h, $chunk);
            fwrite($out, $chunk);
            $written += strlen($chunk);
        }
        gzclose($in);
        fflush($out);
        fclose($out);
        return $written === $size ? hash_final($h) : 'size-mismatch';
    }

    private function verifyDatabase(string $path, array $m): void
    {
        $pdo = new PDO('sqlite:' . $path, null, null, [
            PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
            PDO::SQLITE_ATTR_OPEN_FLAGS => PDO::SQLITE_OPEN_READONLY,
        ]);
        $meta = [];
        foreach ($pdo->query('SELECT k, v FROM mirror_meta') as $r) {
            $meta[$r['k']] = $r['v'];
        }
        if (($meta['build_id'] ?? '') !== $m['build_id']) {
            throw new ImportError('database build id does not match the manifest', 4);
        }
        $count = (int) $pdo->query('SELECT COUNT(*) FROM off_products')->fetchColumn();
        if ($count !== (int) $m['total_rows']) {
            throw new ImportError("database has $count rows, manifest says {$m['total_rows']}", 4);
        }
        foreach ($pdo->query('SELECT source, rows FROM mirror_counts') as $r) {
            if ((int) $r['rows'] !== (int) ($m['sources'][$r['source']]['rows'] ?? -1)) {
                throw new ImportError("row count for {$r['source']} does not match the manifest", 4);
            }
        }
        if (!empty($this->cfg['quick_check'])) {
            $res = (string) $pdo->query('PRAGMA quick_check')->fetchColumn();
            if ($res !== 'ok') {
                throw new ImportError('quick_check failed: ' . $res, 4);
            }
        }
        $pdo = null;
    }

    /** Put next.sqlite live. rename() replaces the old file atomically; open readers keep the old inode. */
    private function swap(string $next): void
    {
        $db = $this->cfg['db_path'];
        if (is_file($db . '-journal') && is_file($db)) {
            // A crash during a patch left a hot journal: let SQLite roll it back now, otherwise it
            // would be "rolled back" into the new file after the rename.
            $pdo = new PDO('sqlite:' . $db, null, null, [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION]);
            $pdo->query('SELECT COUNT(*) FROM mirror_meta')->fetchColumn();
            $pdo = null;
        }
        @unlink($db . '-journal');
        @unlink($db . '-wal');
        @unlink($db . '-shm');
        if (!empty($this->cfg['keep_previous']) && is_file($db)) {
            @unlink($db . '.previous');
            @link($db, $db . '.previous') || copy($db, $db . '.previous');
        }
        if (!rename($next, $db)) {
            throw new ImportError("cannot rename $next to $db");
        }
        @chmod($db, 0664);
    }

    // ------------------------------------------------------------------ patches

    private function applyPatches(array $index): void
    {
        $inst = &$this->state['installed'];
        $todo = array_values(array_filter($index['patches'] ?? [], static fn($p) =>
            is_array($p) && ($p['build_id'] ?? '') === $inst['build_id'] && (int) ($p['seq'] ?? 0) > (int) $inst['applied_seq']));
        usort($todo, static fn($a, $b) => $a['seq'] <=> $b['seq']);
        if (!$todo) {
            return;
        }
        $dir = $this->cfg['work_dir'] . '/patches';
        @mkdir($dir, 0775, true);
        $pdo = null;
        foreach ($todo as $p) {
            if ((int) $p['seq'] !== (int) $inst['applied_seq'] + 1) {
                throw new ImportError("patch sequence gap: have {$inst['applied_seq']}, next is {$p['seq']}");
            }
            if ((int) ($p['schema_version'] ?? 0) !== SUPPORTED_SCHEMA || !preg_match('/^[A-Za-z0-9._-]+\.jsonl\.gz$/', (string) $p['name'])) {
                throw new ImportError('invalid patch entry ' . json_encode($p['name'] ?? null));
            }
            $prog = $this->state['patch_progress'] ?? null;
            if (!is_array($prog) || (int) $prog['seq'] !== (int) $p['seq']) {
                $prog = ['seq' => (int) $p['seq'], 'verified' => false, 'offset' => 0, 'rows' => 0];
            }
            $this->state['patch_progress'] = &$prog;
            $gz = $dir . '/' . $p['name'];
            $jsonl = substr($gz, 0, -3);
            if (!$prog['verified']) {
                if (!$this->download($index['asset_base_url'] . rawurlencode($p['name']), $gz, (int) $p['size'])) {
                    $this->log("patch {$p['seq']}: download continues next run");
                    return;
                }
                if (hash_file('sha256', $gz) !== $p['sha256']) {
                    @unlink($gz);
                    throw new ImportError("patch {$p['seq']}: sha256 mismatch (discarded, retried next run)");
                }
                $in = gzopen($gz, 'rb');
                $out = fopen($jsonl, 'wb');
                while (!gzeof($in)) {
                    $c = gzread($in, 1 << 20);
                    if ($c === false) {
                        throw new ImportError("patch {$p['seq']}: cannot decompress");
                    }
                    fwrite($out, $c);
                }
                gzclose($in);
                fclose($out);
                @unlink($gz);
                $prog['verified'] = true;
                $this->saveState();
            }
            $pdo ??= $this->openWritable();
            $done = $this->applyRows($pdo, $jsonl, $prog, $p);
            if (!$done) {
                $this->log(sprintf('patch %d: %d rows applied so far, continuing next run', $p['seq'], $prog['rows']));
                return;
            }
            $inst['applied_seq'] = (int) $p['seq'];
            $inst['last_patch_at'] = time();
            $meta = $pdo->prepare('INSERT OR REPLACE INTO mirror_meta (k, v) VALUES (?, ?)');
            $meta->execute(['applied_seq', (string) $p['seq']]);
            $meta->execute(['last_patch_at', (string) time()]);
            $meta->execute(['watermarks', json_encode($p['to_watermarks'] ?? new stdClass())]);
            unset($this->state['patch_progress']);
            @unlink($jsonl);
            $this->log(sprintf('patch %d applied (%d rows)', $p['seq'], $prog['rows']));
            $this->saveState();
        }
    }

    private bool $zlibPayload = false;

    private function openWritable(): PDO
    {
        $pdo = new PDO('sqlite:' . $this->cfg['db_path'], null, null, [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION]);
        $pdo->exec('PRAGMA busy_timeout = 15000');
        $pdo->exec('PRAGMA synchronous = NORMAL');
        // 64 MB instead of 2 MB, and no writing before the commit: with the small default SQLite locks the file for the whole
        // batch, and every product page waits (2.7 s measured on 2026-12-23; with these two lines 0.6 s).
        $pdo->exec('PRAGMA cache_size = -65536');
        $pdo->exec('PRAGMA cache_spill = OFF');
        // Keep the rollback journal (never WAL): the file is swapped with rename().
        $mode = strtolower((string) $pdo->query('PRAGMA journal_mode')->fetchColumn());
        if ($mode === 'wal') {
            $pdo->exec('PRAGMA journal_mode = DELETE');
        }
        $enc = $pdo->query("SELECT v FROM mirror_meta WHERE k = 'payload_encoding'")->fetchColumn();
        $this->zlibPayload = $enc === 'zlib';
        return $pdo;
    }

    /** @return bool true when the whole file is applied */
    private function applyRows(PDO $pdo, string $jsonl, array &$prog, array $patch): bool
    {
        $cols = implode(', ', ROW_COLUMNS);
        $sets = implode(', ', array_map(static fn($c) => "$c = excluded.$c", array_slice(ROW_COLUMNS, 1)));
        $stmt = $pdo->prepare("INSERT INTO off_products ($cols) VALUES (" . implode(', ', array_fill(0, count(ROW_COLUMNS), '?')) . ")
            ON CONFLICT(barcode) DO UPDATE SET $sets
            WHERE off_products.off_last_modified IS NULL
               OR (excluded.off_last_modified IS NOT NULL AND excluded.off_last_modified >= off_products.off_last_modified)");
        $payloadIdx = array_search('payload', ROW_COLUMNS, true);
        $fh = fopen($jsonl, 'rb');
        if ($fh === false) {
            throw new ImportError("cannot open $jsonl");
        }
        fseek($fh, (int) $prog['offset']);
        $batches = 0;
        $batchRows = max(1, (int) $this->cfg['batch_rows']);
        try {
            while (true) {
                if ($this->timeLeft() < 15 || ($this->cfg['max_batches_per_run'] > 0 && $batches >= $this->cfg['max_batches_per_run'])) {
                    return false;
                }
                $pdo->exec('BEGIN IMMEDIATE');
                $n = 0;
                $eof = false;
                try {
                    while ($n < $batchRows) {
                        $line = fgets($fh);
                        if ($line === false) {
                            $eof = true;
                            break;
                        }
                        if (trim($line) === '') {
                            continue;
                        }
                        $vals = self::rowValues($line, $patch['seq']);
                        foreach ($vals as $i => $v) {
                            if ($i === $payloadIdx) {
                                // Patches carry plain JSON; store it the way the full build did.
                                if ($this->zlibPayload && is_string($v)) {
                                    $v = gzcompress($v, 6);
                                }
                                $stmt->bindValue($i + 1, $v, $v === null ? PDO::PARAM_NULL : PDO::PARAM_LOB);
                            } else {
                                $stmt->bindValue($i + 1, $v, is_int($v) ? PDO::PARAM_INT : ($v === null ? PDO::PARAM_NULL : PDO::PARAM_STR));
                            }
                        }
                        $stmt->execute();
                        $n++;
                    }
                    $pdo->exec('COMMIT');
                } catch (Throwable $e) {
                    $pdo->exec('ROLLBACK');
                    throw $e;
                }
                // Saved only after COMMIT; re-applying rows after a crash is harmless (idempotent upsert).
                $prog['offset'] = ftell($fh);
                $prog['rows'] += $n;
                $batches++;
                $this->saveState();
                if ($eof) {
                    return true;
                }
            }
        } finally {
            fclose($fh);
        }
    }

    /** @return list<mixed> */
    private static function rowValues(string $line, int $seq): array
    {
        $r = json_decode($line, true);
        if (!is_array($r) || !preg_match('/^\d{8,14}$/', (string) ($r['barcode'] ?? '')) || !in_array($r['source'] ?? null, KNOWN_SOURCES, true)) {
            throw new ImportError("patch $seq: invalid row");
        }
        $vals = [];
        foreach (ROW_COLUMNS as $c) {
            $v = $r[$c] ?? null;
            if (in_array($c, INT_COLUMNS, true)) {
                $v = $v === null ? null : (int) $v;
            } elseif ($v !== null && !is_string($v)) {
                throw new ImportError("patch $seq: column $c has the wrong type");
            }
            $vals[] = $v;
        }
        $vals[array_search('fts_names', ROW_COLUMNS, true)] ??= '';
        $vals[array_search('fts_brands', ROW_COLUMNS, true)] ??= '';
        return $vals;
    }

    // ------------------------------------------------------------------ HTTP

    private function checkUrl(string $url): void
    {
        $scheme = strtolower((string) parse_url($url, PHP_URL_SCHEME));
        if ($scheme !== 'https' && !($scheme === 'http' && !empty($this->cfg['allow_http']))) {
            throw new ImportError("refusing non-HTTPS URL $url");
        }
    }

    private function curl(string $url, int $timeout)
    {
        $this->checkUrl($url);
        $ch = curl_init($url);
        $protocols = CURLPROTO_HTTPS | (!empty($this->cfg['allow_http']) ? CURLPROTO_HTTP : 0);
        curl_setopt_array($ch, [
            CURLOPT_FOLLOWLOCATION => true,      // GitHub release assets redirect to their CDN
            CURLOPT_MAXREDIRS => 5,
            CURLOPT_PROTOCOLS => $protocols,
            CURLOPT_REDIR_PROTOCOLS => $protocols,
            CURLOPT_USERAGENT => $this->cfg['user_agent'],
            CURLOPT_CONNECTTIMEOUT => (int) $this->cfg['connect_timeout'],
            CURLOPT_TIMEOUT => max(1, $timeout),
            CURLOPT_LOW_SPEED_LIMIT => 10240,
            CURLOPT_LOW_SPEED_TIME => 60,
            CURLOPT_SSL_VERIFYPEER => true,
            CURLOPT_SSL_VERIFYHOST => 2,
        ]);
        return $ch;
    }

    private function httpGet(string $url): string
    {
        $ch = $this->curl($url, 60);
        curl_setopt($ch, CURLOPT_RETURNTRANSFER, true);
        $body = curl_exec($ch);
        $code = (int) curl_getinfo($ch, CURLINFO_RESPONSE_CODE);
        $err = curl_error($ch);
        curl_close($ch);
        if ($body === false || $code !== 200) {
            throw new ImportError("GET $url failed: HTTP $code $err");
        }
        return (string) $body;
    }

    /**
     * Resumable download to $dest (appends with an HTTP Range request).
     * @return bool true when $dest has exactly $size bytes
     */
    private function download(string $url, string $dest, int $size): bool
    {
        clearstatcache(true, $dest);
        $have = is_file($dest) ? (int) filesize($dest) : 0;
        if ($have > $size) {
            unlink($dest);
            $have = 0;
        }
        if ($have === $size) {
            return true;
        }
        $timeout = (int) floor($this->timeLeft() - 10);
        if ($timeout < 5) {
            return false;
        }
        $end = $size - 1;
        if ($this->cfg['max_download_bytes_per_run'] > 0) {
            $end = min($end, $have + (int) $this->cfg['max_download_bytes_per_run'] - 1);
        }
        $fh = fopen($dest, 'ab');
        $ch = $this->curl($url, $timeout);
        $restart = false;
        curl_setopt($ch, CURLOPT_RANGE, $have . '-' . $end);
        curl_setopt($ch, CURLOPT_WRITEFUNCTION, static function ($ch, string $data) use ($fh, $have, &$restart): int {
            $code = (int) curl_getinfo($ch, CURLINFO_RESPONSE_CODE);
            if ($code >= 300 && $code < 400) {
                return strlen($data); // redirect body, ignore
            }
            if ($code !== 206 && !($code === 200 && $have === 0)) {
                $restart = $code === 200; // server ignored the Range header
                return 0;                 // abort
            }
            return (int) fwrite($fh, $data);
        });
        curl_exec($ch);
        $code = (int) curl_getinfo($ch, CURLINFO_RESPONSE_CODE);
        $errno = curl_errno($ch);
        $err = curl_error($ch);
        curl_close($ch);
        fclose($fh);
        clearstatcache(true, $dest);
        if ($restart) {
            unlink($dest);
            $this->log("server ignored the Range request for $url; restarting this file");
            return false;
        }
        if ($errno === CURLE_OPERATION_TIMEDOUT) {
            return false; // keep the partial file, resume next run
        }
        if ($errno !== 0 && $errno !== CURLE_WRITE_ERROR || ($code !== 206 && $code !== 200)) {
            throw new ImportError("download of $url failed: HTTP $code, curl $errno $err");
        }
        return (int) filesize($dest) === $size;
    }

    // ------------------------------------------------------------------ helpers

    private function timeLeft(): float
    {
        return $this->deadline - microtime(true);
    }

    /** Test knob: stop after one installed part per run (simulates the 300 s limit). */
    private function stopForTests(): bool
    {
        return !empty($this->cfg['one_part_per_run']);
    }

    private function loadState(): array
    {
        if (!is_file($this->stateFile)) {
            return [];
        }
        $s = json_decode((string) file_get_contents($this->stateFile), true);
        return is_array($s) ? $s : [];
    }

    private function saveState(): void
    {
        $tmp = $this->stateFile . '.tmp';
        file_put_contents($tmp, json_encode($this->state, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE));
        rename($tmp, $this->stateFile);
    }

    private function cleanDir(string $dir): void
    {
        if (!is_dir($dir)) {
            return;
        }
        foreach (scandir($dir) ?: [] as $f) {
            if ($f !== '.' && $f !== '..' && is_file($dir . '/' . $f)) {
                unlink($dir . '/' . $f);
            }
        }
    }

    public function log(string $msg): void
    {
        $line = gmdate('Y-m-d H:i:s') . ' [mirror] ' . $msg . PHP_EOL;
        echo $line;
        $file = $this->cfg['log_file'] ?? '';
        if ($file !== '') {
            if (is_file($file) && filesize($file) > 5 * 1024 * 1024) {
                @rename($file, $file . '.1');
            }
            @file_put_contents($file, $line, FILE_APPEND | LOCK_EX);
        }
    }
}

// ---------------------------------------------------------------------- CLI

if (PHP_SAPI !== 'cli') {
    http_response_code(404);
    exit;
}

$opts = getopt('', ['config:', 'status', 'force-full', 'allow-drop', 'index-url:', 'db:', 'work-dir:', 'budget:', 'help']);
if (isset($opts['help'])) {
    echo "php import.php --config=FILE [--status] [--force-full] [--allow-drop] [--index-url=URL] [--db=PATH] [--work-dir=DIR] [--budget=SECONDS]\n";
    exit(0);
}
$cfg = [
    'index_url' => '',
    'db_path' => '',
    'work_dir' => '',
    'log_file' => '',
    'time_budget' => 240,
    'batch_rows' => 2000,
    'min_ratio' => 0.95,
    'quick_check' => false,
    'keep_parts' => false,
    'keep_previous' => false,
    'allow_http' => false,
    'connect_timeout' => 20,
    'user_agent' => 'Tellidar-Mirror-Import/' . IMPORTER_VERSION . ' (+https://tellidar.com)',
    'max_batches_per_run' => 0,
    'max_download_bytes_per_run' => 0,
    'one_part_per_run' => false,
];
// Hostinger's "PHP" cron type only takes the script path: default to import-config.php beside it.
if (!isset($opts['config']) && is_file(__DIR__ . '/import-config.php')) {
    $opts['config'] = __DIR__ . '/import-config.php';
}
if (isset($opts['config'])) {
    $file = (string) $opts['config'];
    $user = is_file($file) ? require $file : null;
    if (!is_array($user)) {
        fwrite(STDERR, "config file $file not found or does not return an array\n");
        exit(1);
    }
    $cfg = array_merge($cfg, $user);
}
foreach (['index-url' => 'index_url', 'db' => 'db_path', 'work-dir' => 'work_dir', 'budget' => 'time_budget'] as $flag => $key) {
    if (isset($opts[$flag])) {
        $cfg[$key] = $key === 'time_budget' ? (int) $opts[$flag] : (string) $opts[$flag];
    }
}
if ($cfg['work_dir'] === '' && $cfg['db_path'] !== '') {
    $cfg['work_dir'] = dirname($cfg['db_path']) . '/mirror-work';
}
foreach (['index_url', 'db_path', 'work_dir'] as $k) {
    if ($cfg[$k] === '') {
        fwrite(STDERR, "missing setting: $k (see import-config.sample.php)\n");
        exit(1);
    }
}
$cfg['time_budget'] = max(30, min(290, (int) $cfg['time_budget']));
@set_time_limit((int) $cfg['time_budget'] + 50);
ini_set('memory_limit', '256M');

exit((new MirrorImporter($cfg, $opts))->run());
